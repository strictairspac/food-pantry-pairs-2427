# 栖谷粮站·双主粮替换单

栖谷 8 人社区常温粮站根据家庭人数、饮食标签和原料交叉接触申报，从两组可互替的主粮配套中发放同批组合。

交接结果为附追溯标签、安全回避理由和同批冻结凭证的主粮发放单。

## 本地运行

使用 Python 3.11.2。应用只依赖标准库，SQLite 以 WAL 模式保存状态。
在新数据文件上运行演示。命令接受 JSON 文件，也可使用 `-` 从标准输入读取。

```sh
export CATALOG_DB=data/example.sqlite3
python3 -m app seed
python3 -m app demo
python3 -m app --actor demo-viewer --role viewer search examples/query.json
python3 -m app --actor demo-viewer --role viewer search examples/dirty-query.json
python3 -m app operate examples/operation.json --key sample-operation
python3 -m app --actor demo-viewer --role viewer search examples/after-query.json
python3 -m app deltas --limit 4
python3 -m unittest
```

正常样例首条结果为 `G-RICE+P-LENT`。异常样例命令报告结构化输入错误。
可在已配置 pytest 的测试环境中运行 `pytest -q`。

## 双供应商谷豆谜面（`app riddle`）

`app/domain/riddle.py` 用甲乙两家、各供谷豆的场景固定住一组配套规则，纯标准库、不触碰数据库：

```sh
python3 -m app riddle examples/riddle-request.json
printf '{"intake":"H-0004","people":4,"day":20,"quarantine":["yi-grain-01"]}' | python3 -m app riddle -
```

- **四种来源搭配列齐**：谷、豆按供应商做完整笛卡尔积，输出甲谷甲豆、甲谷乙豆、乙谷甲豆、乙谷乙豆四栏；
  `legacy_source_manifest` 保留历史清单的缺陷——漏掉「乙谷配甲豆」，`missing_sources` 定位该缺失栏。
- **32 批登记**：每种货拆成 32 个批号（`jia-grain-01…32` 等），货本身不变，批号用于追溯。
- **推荐一套**：四口之家在领取日 20，甲谷剩 1 天到下次开站前（`< min_days=2`）不可发；
  乙谷一大袋即够，按总袋数升序优先「少拎一袋」。
- **领粮凭条**：逐行写准实发批号与袋数（袋数按人数/每袋人份向上取整）。
- **封存避让**：`quarantine` 把批号置为 `quarantined`，新清单与推荐立即避开该批。
- **重试不重复扣粮**：`IssueLedger` 以 intake 为键、加锁原子扣减，同户重放返回原凭条且库存只扣一次。
- **并发延迟**：`tests/test_riddle.py` 起四个 HTTP 窗口并发查单，断言每次等候低于 25 毫秒。

## 业务流程

- 08:20 导入每个供应批的原料和交叉接触声明。
- 09:00 格外核对上游未填的原料声明。
- 09:10 家庭出示人数与避让标签。
- 09:15 从不同供应商的谷物和豆类组合挑选。
- 09:20 确认配套时同扣两个原料批。
- 09:30 供应方停用一批原料，后续检索即时切换。

## HTTP 服务

通过环境变量传入三枚不同、长度至少 24 位的 ASCII 令牌。
`viewer` 可查询和反馈，`editor` 可导入和预演，`publisher` 可发布、回滚和审计。
`CATALOG_DB` 指定本地 SQLite 文件。`CATALOG_PORT` 可覆盖 Compose 的宿主机端口。

```sh
export CATALOG_VIEWER_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
export CATALOG_EDITOR_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
export CATALOG_PUBLISHER_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
docker compose up --build -d
```

默认 Compose 端口为 19833，健康检查为 `/healthz`。本地可运行 `python3 -m app serve --seed`。
可用接口见 [HTTP 字段](docs/http.md)，上线与回滚规则见 [变更发布](docs/releases.md)。

## 目录结构

```text
app/                  Python 应用入口、命令和 HTTP 服务
  access.py           三角色授权与请求身份
  cli*.py             JSON 子命令、输入解析和错误退出
  http_api.py         ThreadingHTTPServer 与请求并发上限
  protocol.py         版本化 HTTP 路由及 JSON 请求边界
  db.py / schema.py   SQLite WAL 初始化、事务和表约束
  inventory.py        有序输入、软撤回与草稿快照
  postings.py         版本化倒排词项及增量更新
  releases.py         发布代次、校验与回滚
  release_checks.py   样例预演及校验签名
  search.py           请求读取固定代次并分发给领域引擎
  mutations.py        在同一事务内执行领域操作和重新发布
  feedback.py        曝光与反馈登记
  journal.py         幂等回执和审计事件
  domain/            本业务查询、写入规则与演示数据
    contracts.py    项目约定、演示数据和可用操作
    engine.py       在线检索、推荐或答案选择
    workflow.py     业务变更校验及生成记录变更
    nutrition.py     查询和写入共用的业务规则
tests/               unittest 业务规则、并发、发布与端到端测试
examples/            正常查询、异常查询和上线操作 JSON
docs/                HTTP 合约和发布运行说明
Dockerfile           固定到 Python 3.11.2 的基础镜像
compose.yaml         API 服务和 SQLite 命名卷
requirements.txt     空依赖清单
pyproject.toml       工程元数据和可选 pytest 发现配置
```
