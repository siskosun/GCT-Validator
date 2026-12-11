# GCT Validator（通用半成品 v0.1）

独立、离线的游戏配置旁路审查器。它不接管导表、修改源配置或启动游戏引擎。先从实际配置和策划文档生成候选 YAML，再由策划/程序确认规则，最后执行确定性校验。

## 安装和快速体验

    python -m venv .venv
    # Windows: .venv\Scripts\activate
    # macOS/Linux: source .venv/bin/activate
    python -m pip install -e ".[fast,scripts,test]"
    gct validate --template examples/confirmed.yaml --root examples/data --require-confirmed
    gct validate --template examples/confirmed.yaml --root examples/bad --require-confirmed
    python -m pytest -q

基础安装：python -m pip install -e . 。fast 提供 Calamine 和 Rust Schema 校验器，scripts 提供 Lua/JS 静态解析，docs 提供 MarkItDown 和 OpenAI SDK。未安装 fast 时，XLSX/XLSM 回退到 OpenPyXL，规则回退到 jsonschema。只安装需要的组件。

## 完整流程

    gct infer --layout examples/layout.yaml --root examples/data --out draft.yaml
    gct propose-doc --template draft.yaml --table DropPool --doc examples/fields.md --out proposed.yaml
    gct review --template proposed.yaml --out review.csv
    gct validate --template proposed.yaml --root examples/data --report sample-review.json

检查 review.csv 和 sample-review.json。候选规则失败报告为 warning，包含文档原文或样本来源；不要自动确认。复制 proposed.yaml 为 approved.yaml，删去误推规则、修订冲突、逐条设置 confirmed: true。用 Git diff/PR 审阅 YAML。CSV 是审阅清单，不是自动回写或批量批准入口。

    gct validate --template approved.yaml --root examples/data --report result.json --require-confirmed

规则模板和原始配置均为只读输入；命令默认拒绝覆盖输出文件，显式 --force 才会覆盖。退出码：0 无阻断错误（可能有候选警告或 draft）；1 确认规则或结构错误；2 加载失败、模板非法或 --require-confirmed 发现未审查表。每表至少一条已确认规则不等于覆盖全部业务风险；CI 应审阅剩余候选规则。

## YAML 合约

示例见 examples/confirmed.yaml。version: 1；tables 是逻辑表名到文件布局的映射。字段对应规则列表，每一条规则独立记录 kind、source、evidence、confirmed、value。source 支持 sample、doc、ai_inferred、manual。非 manual 必须有 evidence，所有自动生成规则默认未确认。

支持 type（int、number、str、bool、list、map）、required、min、max、enum、pattern、micro、ref；table_checks 支持 unique（组合主键）、group_sum（分组求和及 tolerance）、expr（左右列 eq/ne/lt/le/gt/ge）。不接受任意表达式、SQL、模板内代码或插件路径。数值范围和求和用 Decimal，不依据历史样本极值自动设定阈值。

复合字符串示例：rewards 为 1001:5|1002:10，micro 的 value 配置 sep: '|'、pair_sep: ':'、key_type: int、val_type: int；ref 规则指定 path: key、target_table: Item、target_field: id；min 可指定 path: val。普通数值列表 10,20,30 用 sep: ','、item_type: int、子规则 path: item。必须先确认解码规则再确认依赖它的子规则。

## 格式和坐标

| 格式 | 读取方式 | 定位 |
|---|---|---|
| XLSX/XLSM | Calamine 或 OpenPyXL | 文件、工作表、单元格 |
| XLS/XLSB/ODS | Calamine（fast） | 文件、工作表、单元格；公式缓存未审计 |
| CSV/TSV | Python csv | 记录起始物理行、字段列序号 |
| JSON/JSON5 | json/json5 | 文件及数据路径（不声称源码行号） |
| YAML | ruamel.yaml | 文件、行、列、路径 |
| Python | ast 白名单 | 文件、行、列、路径 |
| Lua/JS | Tree-sitter 白名单（scripts） | 文件、行、列、路径 |

Excel 多行表头用 header_row、data_start_row、type_row 显式指定（从 1 开始）。多工作表必须指定 sheet；每个 sheet 可定义为独立逻辑表。CSV/TSV 同样支持多行布局，encoding 可改为 gb18030 等。

结构化格式默认根为记录数组，也可配置 record_path: [data, items] 指向数组，或 key_field: id 从字典键注入 ID。Python 只支持单个字面量/赋值；Lua 支持 return 字面量表；JS 支持 export default、单一变量赋值或 module.exports 字面量。动态语法、调用、导入、计算、Lua 混合表和 Lua 转义字符串会明确失败，不静默跳过。

XLSX 读取缓存值，不计算公式，未缓存的公式报告 FORMULA_NO_CACHE，Excel 错误值报告 CELL_ERROR。旧格式报告 FORMULA_UNCHECKED。大型表先以实际文件进行性能测试；没有承诺秒级或倍数加速。

## 文档抽取

离线：MD/TXT 或通过 MarkItDown（docs）转换的文档，支持显式字段表，列名 field/字段、type/类型、min/最小值、max/最大值、required/必填、enum/枚举（JSON 数组）、ref/引用（逻辑表名.字段）。复杂自然语言不依赖猜测性正则，使用可选 AI 接口或手工补充。

    python -m pip install -e ".[docs]"
    gct propose-doc --template draft.yaml --table DropPool --doc design.docx --ai-model YOUR_MODEL --out proposed.yaml

此命令仅在提供 --ai-model 时调用 OpenAI API，使用 OPENAI_API_KEY 环境变量；会发送文档内容和字段名，不发送配置样本值。须先获得部门数据出境/第三方处理许可。结构化输出经 Pydantic 验证，文档引文必须能在转换文本中找到。引文存在不代表规则解释正确。模型不参与 validate，也不能批准规则。模型调用失败直接报错。转换后的字段表若与样本冲突，保留不同来源规则，通过 validate 的候选告警发现冲突；最终由人工确定，不覆盖既有确认规则。

## 部门接入

每个部门提交脱敏材料（不要上传真实敏感配置到公共仓库）：
1. 两到三份配置文件，包括合法与已知错误样本；
2. 字段含义、表头布局、分隔符、主外键、特殊值和公式处理规则；
3. 业务规则、允许例外、错误/警告等级及验收案例；
4. 文件格式或导表工具版本。

优先修改独立模板，只有公共契约无法表达的格式/业务规则才扩展代码。gct_validator.readers.register_reader 是受信任 Python 适配接口，返回 Data/Row/Location；调用方显式注册，YAML 不可加载可执行代码。新增领域算子应先写验收用例再扩展模型和 engine。不要为不同部门 fork 内核。

## 开源复用与边界

- openpyxl、python-calamine：工作簿读取；ruamel.yaml：YAML；jsonschema/jsonschema-rs：标准类型、枚举、模式检查；Tree-sitter：静态脚本；MarkItDown/OpenAI SDK：可选文档转换和结构化候选。
- 固定关系检查用 Python 哈希索引/分组，不引入 DuckDB SQL 编译器或任意 SQL。扁平规则直接生成少量 Schema，不引入 GenSON 的嵌套结构。可根据实际性能数据再调整。
- 这是通用基础，不是已适配任何具体游戏的生产审核系统。多行表头布局需要确认；微格式探测只是候选；非字面量脚本和复杂配置语义需要部门适配。未对真实部门数据、外部 AI 或大表性能进行验收。配置合法不代表数值平衡或业务正确。
