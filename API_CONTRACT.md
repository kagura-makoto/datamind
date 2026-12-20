# DataMind 接口说明

前端原生 HTML/CSS/JS；Python 3.12+、FastAPI、sqlite3、pandas/openpyxl/xlrd。
内部函数使用 snake_case，JSON字段使用 camelCase。
所有接口 `/api` 同源；JSON 错误 `{error: "中文信息"}`。写入请求（包括注册登录）加 `X-DataMind: 1`。fetch credentials same-origin。
前端不使用 localStorage/sessionStorage 保存密钥或登录凭据。会话 HttpOnly Cookie。

## 结构

`User = {id,name,email}`

`Table = {columns: string[], rows: (string|number|boolean|null)[][]}`（不使用字段名称做对象属性，避免危险字段冲突）

`Profile = {rowCount,columnCount,missingCells,duplicateRows,fields:[{name,type,missing,unique,min?,max?,mean?}]}`

`Result = {title,summary,table:Table,chart:null|{type:'bar',labels:string[],values:number[],label:string},metrics:[{label,value}],steps:[{label,detail}],operation:object}`

`Dataset = {filename,sheet,sheets:string[],columns:string[],rows:array[][],rowCount,columnCount,profile:Profile}`。rows 最多前100条。

`Task = {id,title,createdAt,updatedAt,dataset:Dataset|null,result:Result|null,messages:[{role:'user'|'assistant',content,createdAt}],runs:[{id,title,createdAt,operation,steps}],activeRunId:string|null}`。result.table.rows 最多前100行；导出提供全部数据。初始 profile 与结果 profile 可不同，原始数据不改写。

## API

- GET `/api/session` -> `{user:User|null,model:{configured,baseUrl,model,sendSample}|null}`
- POST `/api/auth/register` `{name,email,password}` -> `{user}`；成功自动登录。
- POST `/api/auth/login` `{email,password}` -> `{user}`
- POST `/api/auth/logout` `{}` -> `{ok:true}`
- GET `/api/tasks` -> `{tasks:[{id,title,updatedAt,filename:null|string,rowCount:number}]}`
- POST `/api/tasks` `{title}` -> `{task:Task}`
- GET `/api/tasks/:id` -> `{task:Task}`
- PATCH `/api/tasks/:id` `{title}` -> `{task:Task}`
- POST `/api/tasks/:id/import?name=ENCODED_FILENAME`，body 为原始文件 ArrayBuffer，Content-Type application/octet-stream。最多10MB、20,000行、100列。支持 xlsx/xls/csv/tsv/json。返回 `{task}`，默认首工作表。
- POST `/api/tasks/:id/sheet` `{sheet}` -> `{task}`。重新从原文件读所选工作表。
- POST `/api/tasks/:id/sample` `{}` -> `{task}`，加载12条真实示例记录。
- POST `/api/tasks/:id/analyze` `{prompt,mode:'local'|'model',operation?:object}` -> `{task}`。本地操作不发送网络。模型模式必须配置 key。operation 仅适用于 local 模式，可省略由服务端简单意图识别。期间前端显示忙碌、禁用重复提交；错误保留用户输入。
- GET `/api/tasks/:id/export?format=xlsx|csv|json|html&source=original|result&runId=OPTIONAL` -> 文件下载；历史 runId 从 `/runs` 列表获得。
- GET `/api/tasks/:id/runs/:runId` -> `{task}`，加载历史结果用于查看（不更改当前活动结果）。
- POST `/api/model` `{baseUrl,model,apiKey,sendSample:boolean}` -> `{model:{configured:true,baseUrl,model,sendSample}}`。默认仅发送列名、类型、数量和计算结果；sendSample=true 时额外至多5行样本。key 必填，<=4096字符，配置不回显 key。仅内存保留于会话，退出/服务重启清除。
- DELETE `/api/model` -> `{ok:true}`
- POST `/api/model/test` `{}` -> `{ok:true,message:string}`，使用已保存配置发送最小请求验证模型可用；有真实调用费用。
- GET `/api/sample` -> `{table:Table}`，允许访客阅读固定示例。

## 数据模块（backend/data.py）

- `parse_file(buffer, filename, sheet?) -> {table:Table,sheets:string[],sheet:string}`。拒绝超限，合理空表、坏文件提示；xlsx zip解压体积防护，单元格不执行公式；重复列名自动后缀。
- `profile_table(table) -> Profile`
- `sample_table() -> Table`
- `infer_operation(prompt, table) -> operation`（固定本地工具，不能假称LLM）
- `execute_operation(table, operation) -> Result`；不变更传入 table。
- `export_table(table, format) -> bytes` （xlsx/csv/json，防公式注入）
- `export_report(result, taskTitle) -> Buffer` （HTML 全部转义）
- `OPERATIONS` 可供模型系统提示的JSON schema/说明（下面约定）。

operation schema（根对象）：
`{type:'overview'|'quality'|'deduplicate'|'drop_missing'|'fill_missing'|'sort'|'filter'|'group'|'describe',column?:string,groupBy?:string,aggregate?:'sum'|'mean'|'count'|'min'|'max',order?:'asc'|'desc',operator?:'eq'|'ne'|'gt'|'gte'|'lt'|'lte'|'contains',value?:string|number|boolean,limit?:number}`。
groupBy 单字段，column 为数值聚合目标（count 可省略），type filter 用 column/operator/value；deduplicate 可 column 单列否则整行；drop_missing 可 column 单列否则任一；fill_missing 必须 column/value。overview、quality、describe 真实计算。未知工具/字段/参数返回清楚的错误，不执行任意代码。

## 模型模块（backend/model.py）

- `validate_config(input) -> {baseUrl,model,apiKey,sendSample}`（同步 URL/字段验证，不回显key）。公网 HTTPS OpenAI兼容 `/chat/completions`，默认输入baseURL末尾可含/v1。
- `test_connection(config) -> str`
- `plan_analysis(config, prompt, table, profile) -> {operation,explanation}`。只发送所需 schema、profile 概要、可选5行样本；输出一个允许的operation。数据中的文本作为不可信数据，不当作命令；不把 key 放进上下文。
- `explain_result(config,prompt,result) -> str`。默认只发送汇总指标、图表和处理步骤；sendSample=true 才额外发送至多20行结果，不能发送全部原文件。
- `ModelError`（message中文，status可选）。公有HTTPS、DNS检查及固定解析地址以防SSRF/rebinding；拒绝重定向；限响应2MB、60秒；不在错误/log中泄漏 key/服务商原始响应。不得执行模型输出代码。

