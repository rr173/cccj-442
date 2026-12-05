# 遥感教学联盟可复现实验挑战后端

一个仅依赖 Python 3.11 标准库的 HTTP 后端，用 SQLite 持久化，实现：

- 每轮向所有队伍发布**同一份有序预测目标编号清单**；
- 每个清单编号必须恰好有一条合法预测，缺项、多项、重复项或非法标签整份拒绝，且不产生当前提交；
- 按样本归属、队伍曝光报备和提交队伍交集计算盲测得分；
- 一次冻结生成不可变评分版（board version），保留样本归属快照、报备快照、预测快照和分数；
- 冻结后、公布前不向队伍反馈分数；公布后队伍只能看自己的预测、正确数和公共排序；
- 真实标签对评测员可见，对队伍仅在管理员**明确解封**后可读；
- 发布后发现泄漏时，旧公开榜保留并标记失效，生成以旧榜版本为依据的补赛轮；
- 补赛资格严格等于旧榜有效提交队；每队补赛只接受一次有效新预测；旧预测不会被复制或当作补赛提交；
- 新补赛榜与旧榜双向可追踪，并提供自动链路校验。

## 快速复现

无需安装第三方依赖。在仓库根目录执行：

```bash
# 端到端启动真实 HTTP 服务（临时端口 + 临时 SQLite），执行完整业务剧本和 144 项断言
bash scripts/run_repro.sh

# 或直接运行
PYTHONPATH=src python3 scripts/reproduce_demo.py

# 单元/回归测试（其中一个测试会再次运行端到端剧本）
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

最近一次本地运行结果：

- `scripts/reproduce_demo.py`：`ALL REPRODUCTION CHECKS PASSED: 144 checks`；
- `unittest`：`Ran 7 tests ... OK`；
- 结构化核对报告写入 `data/reproduction-report.json`，包含旧榜 ID、补赛轮 ID、补赛榜 ID、共同样本和 trace checks。

复现剧本覆盖的场景包括：A/B/C 三队初榜、D 队不交初榜但报备；A/B 报备不同批次；管理员纠正 S5 归属；冻结后共同样本为 `S1..S4`；A/B 同为 3 正确并按提交时间排序；发布、越权读取、标签解封；发布后 S1 泄漏并作废旧榜；补赛共同样本为 `S2..S4`；D 被拒绝；A/B/C 各只有一次有效补赛；旧榜保留且新榜可追踪；空交集和无提交榜单禁止发布。

## 启动常驻 HTTP 服务

```bash
export RS_ADMIN_TOKEN="请改成随机管理员令牌"
bash scripts/run_server.sh \
  --db data/challenge.db \
  --host 127.0.0.1 \
  --port 8000
```

也可以直接从仓库根目录使用入口 shim：

```bash
PYTHONPATH=src RS_ADMIN_TOKEN=change-me \
  python3 -m rs_challenge.server \
  --db data/challenge.db --host 127.0.0.1 --port 8000

# 或无需设置 PYTHONPATH
RS_ADMIN_TOKEN=change-me python3 app.py --db data/challenge.db --host 127.0.0.1 --port 8000

# 常用任务
make repro
make test
make compile
make serve
```

健康检查：

```bash
curl -s http://127.0.0.1:8000/health
curl -s http://127.0.0.1:8000/api
```

默认管理员令牌为 `rs-admin-dev-token`，仅适合本机复现；任何非本地部署都应通过 `RS_ADMIN_TOKEN` 覆盖，并在反向代理后启用 TLS 与访问控制。

## 代码结构

```text
src/rs_challenge/
  db.py             SQLite schema、时间/JSON/令牌哈希工具
  errors.py         HTTP 业务错误
  service.py        全部领域规则、事务、冻结、发布、泄漏补赛和 trace
  server.py         stdlib ThreadingHTTPServer 路由与 JSON 处理
  http_harness.py   测试/复现脚本使用的 HTTP 客户端和临时服务器夹具
scripts/
  reproduce_demo.py 端到端可复现核对剧本（144 项断言）
  run_repro.sh      运行复现剧本
  run_server.sh     启动后端
tests/
  test_rules.py     清单校验、时间/队号排序、空交集、补赛资格单元测试
  test_reproduction_script.py
README.md
pyproject.toml
```

## 核心生命周期与计分规则

### 1. 建轮与发布相同清单

管理员创建轮次时提供：

```json
{
  "round_id": "round-2026-01",
  "title": "2026 遥感教学挑战第一轮",
  "manifest": ["S001", "S002", "S003"],
  "allowed_labels": [0, 1],
  "feature_fields": ["blue", "green", "red", "nir", "ndvi"],
  "training_samples": [
    {"sample_id": "T1", "features": {"ndvi": 0.8}, "label": 1}
  ],
  "target_samples": [
    {"sample_id": "S001", "true_label": 0, "features": {"ndvi": 0.1}},
    {"sample_id": "S002", "true_label": 1, "features": {"ndvi": 0.7}}
  ],
  "deadline": "2026-12-10T00:00:00Z"
}
```

- `manifest` 是每轮开赛时发给所有队的相同目标编号有序清单；
- `allowed_labels` 是合法预测值集合，JSON 类型也严格比较（`true` 不等于 `1`）；
- `training_samples` 的特征和训练标签可通过公开材料接口读取；
- `target_samples[].true_label` 是评测员私有真值，不会出现在公开材料或队伍结果中。

### 2. 队伍上传预测

队伍使用固定身份令牌：

```bash
curl -X POST http://127.0.0.1:8000/api/rounds/round-2026-01/predictions \
  -H "Authorization: Bearer <team-token>" \
  -H "Content-Type: application/json" \
  -d '{"predictions":{"S001":0,"S002":1,"S003":1}}'
```

也支持列表形式：

```json
{
  "predictions": [
    {"sample_id": "S001", "prediction": 0},
    {"sample_id": "S002", "prediction": 1},
    {"sample_id": "S003", "prediction": 1}
  ]
}
```

服务端会检查：

- JSON 对象重复键直接拒绝；
- 列表中重复 `sample_id` 拒绝；
- 缺少清单编号、包含清单外编号拒绝；
- 预测值不在 `allowed_labels` 中拒绝；
- 任一错误都返回 `400 PREDICTION_MANIFEST_MISMATCH` 或 `PREDICTION_LABEL_ILLEGAL`，并且不插入当前提交。

初榜在冻结前允许用新的完整合法预测替换当前预测；历史版本保留，当前版本指针指向最新有效提交。被拒绝的修改不会破坏上一份有效预测。

### 3. 报备与样本归属变化

队伍报备自己的模型曾接触某批真值：

```bash
curl -X POST \
  http://127.0.0.1:8000/api/rounds/round-2026-01/exposure-reports \
  -H "Authorization: Bearer <team-token>" \
  -d '{"sample_ids":["S002","S003"],"reason":"模型训练数据曾包含该批标签"}'
```

样本管理员纠正归属或宣布样本公开：

```bash
curl -X POST http://127.0.0.1:8000/api/admin/sample-attributions \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN" \
  -d '{
    "reason": "核实 S001 实为训练样本",
    "changes": [
      {"sample_id": "S001", "attribution": "training"},
      {"sample_id": "S004", "attribution": "public", "reason": "测试样本已公开"}
    ]
  }'
```

归属状态包括：

- `blind_test`：仍可参与盲测；
- `training`：归属纠正为训练样本，不再按盲测目标计分；
- `public`：真值已公开，对所有队失去盲测资格；
- `excluded`：管理员排除。

每次归属变化都写入 `sample_attribution_events`，冻结快照记录当时状态。

### 4. 冻结与共同样本交集

管理员冻结：

```bash
curl -X POST \
  http://127.0.0.1:8000/api/admin/rounds/round-2026-01/freeze \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN" \
  -d '{"note":"第一轮锁榜"}'
```

冻结在一个 SQLite 写事务和服务锁内完成，避免“泄露纠正”和“最后提交”形成混杂版。规则为：

1. 找出该轮所有队的当前有效提交；若设置了 `deadline`，晚于截止时间的当前提交不进入排位；
2. 只有这些按时有效提交队参与交集；没有提交的队及其报备被忽略；
3. 全局可计分样本为当前归属仍为 `blind_test` 的清单编号；
4. 对每支参赛队，再扣除该队在本轮的有效曝光报备样本；
5. 所有参赛队个人合格集的交集就是该榜共同样本 `C`，顺序沿用发布清单；
6. 每队只在 `C` 上计算正确数：

```text
correct_count(t) = Σ_{s ∈ C} [prediction_t(s) == true_label(s)]
```

7. 排序键严格为：

```text
correct_count DESC, effective_submission_at ASC, team_id ASC
```

其中初榜允许修改时，`submitted_at` 取冻结时当前有效版本的提交时间；同一时间再按 `team_id` 升序，因此不会出现并列名次歧义。

冻结结果是不可变 `board_versions` 行，包含：

- `common_sample_ids`；
- `eligibility_snapshot`（清单、当时归属、报备、各队合格/排除集、排除原因、进入队）；
- `board_scores`（排名、正确数、提交 ID、完整预测快照、逐样本判分，仅管理员/评测接口可见）；
- `board_events`。

若没有任何按时有效提交，榜单状态为 `blocked_no_submissions`；若共同样本为空，状态为 `blocked_empty`。二者都不能发布，发布接口返回：

- `409 NO_QUALIFYING_SUBMISSIONS`；
- `409 COMMON_SAMPLES_EMPTY`。

管理员在未发布前应用新的纠正后可再次冻结；新冻结生成 `version_no+1`，旧的未发布草稿被标记为 `superseded`，不会与新状态混合。

### 5. 公布与标签解封

冻结后发布指定版本：

```bash
curl -X POST \
  http://127.0.0.1:8000/api/admin/boards/<board_id>/publish \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN"
```

发布后轮次关闭提交，榜单状态变为 `published`，之后任何预测修改都会被拒绝。

匿名/队伍公共排序：

```bash
curl -s http://127.0.0.1:8000/api/boards/<board_id>
```

队伍查看自己的结果：

```bash
curl -s http://127.0.0.1:8000/api/boards/<board_id>/my-result \
  -H "Authorization: Bearer <team-token>"
```

队伍响应包含：

- 自己的锁定预测 `my_result.prediction`；
- 名次、正确数、共同样本数、有效提交时间和提交 ID；
- 公共排序；
- 共同样本范围。

为避免通过逐样本对错反推真值，队伍接口不返回 `correct_sample_ids/incorrect_sample_ids`；这些审计细节只在管理员 board 视图和 trace 中提供。

标签默认封存。管理员明确解封：

```bash
curl -X POST \
  http://127.0.0.1:8000/api/admin/boards/<board_id>/unseal \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN"

curl -s http://127.0.0.1:8000/api/boards/<board_id>/labels \
  -H "Authorization: Bearer <team-token>"
```

解封前队伍标签接口返回 `403 LABELS_SEALED`。评测员始终可通过以下管理员接口读取真值：

```bash
curl -s http://127.0.0.1:8000/api/admin/boards/<board_id>/labels \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN"
```

### 6. 发布后泄漏与补赛

发现发布后泄漏时，对已发布旧榜调用：

```bash
curl -X POST \
  http://127.0.0.1:8000/api/admin/boards/<old_board_id>/invalidate \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN" \
  -d '{
    "reason": "发布后发现 S001 真值已公开",
    "leak_sample_ids": ["S001"],
    "corrections": [
      {"sample_id": "S002", "attribution": "excluded", "reason": "补赛前人工排除"}
    ],
    "deadline": "2026-12-20T00:00:00Z"
  }'
```

该事务会：

1. 把旧榜状态改为 `invalidated`，保存原因和时间；旧榜分数、预测快照和公共排序保持不变；
2. 原子应用泄漏样本/纠正的归属变更；
3. 创建一个 `kind="makeup"` 的新补赛轮，复制相同清单、合法标签、特征字段和训练样本配置；
4. 将补赛轮 `eligible_team_ids` 设为**旧榜 `board_scores` 中的队伍集合**（按旧排名顺序）。旧榜没有提交的队不会进入；
5. 把合格队在旧轮中的有效曝光报备复制到补赛轮，并保留 `source_report_id`，因为“模型曾接触标签”这一事实不会因补赛重置；
6. 不复制任何旧提交或旧预测。

补赛提交仍走同一预测校验接口：

```bash
curl -X POST \
  http://127.0.0.1:8000/api/rounds/<makeup_round_id>/predictions \
  -H "Authorization: Bearer <eligible-team-token>" \
  -d '{"predictions": {...}}'
```

规则：

- 非旧榜队返回 `403 NOT_MAKEUP_ELIGIBLE`；
- 补赛中第一次完整合法提交被接受后即成为唯一补赛预测；
- 第二次有效提交返回 `409 MAKEUP_SUBMISSION_ALREADY_ACCEPTED`；
- 无效请求整份拒绝且不占用这一次有效提交机会；
- 即使补赛预测数值恰好与旧预测相同，它也是新的 `submission_id`、属于补赛轮，服务端和 trace 明确区分。

补赛冻结/发布与初榜相同。补赛榜的 `source_board_id` 指向旧榜；发布补赛榜时，旧榜写入 `replacement_board_id`。

### 7. 可追踪关系核对

```bash
curl -s \
  http://127.0.0.1:8000/api/admin/boards/<old_board_id>/trace \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN" | python3 -m json.tool
```

trace 返回：

- 请求榜单、所属轮、源榜、补赛轮、替代榜和事件流；
- `checks.checks` 自动核对：
  - 旧榜仍保留且为 `invalidated`；
  - 旧分数快照仍存在；
  - 补赛轮链接到旧榜；
  - 补赛资格集合恰好等于旧榜提交队；
  - 补赛榜链接回旧榜且已发布；
  - 补赛队伍与资格集合一致；
  - 新旧 `submission_id` 不相交；
  - 旧榜指向已发布替代榜；
- `all_passed` 为所有检查的合取。

`scripts/reproduce_demo.py` 还会直接比较 HTTP 响应和数据库派生关系，并把结果写入 `data/reproduction-report.json`。

## HTTP 接口速查

所有写接口使用 JSON；除健康检查和公开读接口外，都需要：

```http
Authorization: Bearer <admin-or-team-token>
```

| 方法 | 路径 | 身份 | 说明 |
| --- | --- | --- | --- |
| GET | `/health` | 公开 | 健康检查和 UTC 时间 |
| GET | `/api` | 公开 | 接口索引 |
| GET | `/api/rounds` | 公开 | 轮次列表 |
| POST | `/api/admin/rounds` | 管理员 | 创建并开赛 |
| GET | `/api/rounds/{round_id}` | 公开 | 轮次详情 |
| GET | `/api/rounds/{round_id}/manifest` | 公开 | 相同目标清单和合法标签 |
| GET | `/api/rounds/{round_id}/public-materials` | 公开 | 特征字段和公开训练样本 |
| POST | `/api/rounds/{round_id}/predictions` | 队伍 | 提交/替换初榜预测；补赛仅一次有效 |
| GET | `/api/rounds/{round_id}/predictions/me` | 队伍 | 查看自己当前预测 |
| POST | `/api/rounds/{round_id}/exposure-reports` | 队伍 | 报备标签接触批次 |
| GET | `/api/rounds/{round_id}/exposure-reports/me` | 队伍 | 查看自己的报备 |
| GET | `/api/boards/{board_id}` | 公开/管理员 | 已发布/失效榜公开视图；管理员令牌返回完整审计视图 |
| GET | `/api/admin/boards/{board_id}` | 管理员 | 规范管理员榜单详情（含预测快照和逐样本判分） |
| GET | `/api/boards/{board_id}/my-result` | 队伍 | 自己的预测、正确数和公共排序 |
| GET | `/api/boards/{board_id}/labels` | 队伍 | 解封后读取真值 |
| POST | `/api/admin/teams` | 管理员 | 创建固定队伍身份 |
| GET | `/api/admin/teams` | 管理员 | 队伍列表 |
| GET | `/api/admin/samples?round_id=...` | 管理员 | 样本及真值 |
| PUT | `/api/admin/samples/{sample_id}` | 管理员 | 创建/更新样本 |
| POST | `/api/admin/sample-attributions` | 管理员 | 批量归属纠正 |
| GET | `/api/admin/samples/{sample_id}/events` | 管理员 | 归属历史 |
| GET | `/api/admin/rounds/{round_id}/exposure-reports` | 管理员 | 全部报备 |
| GET | `/api/admin/rounds/{round_id}/boards` | 管理员 | 某轮全部冻结版 |
| POST | `/api/admin/rounds/{round_id}/freeze` | 管理员 | 冻结并计分 |
| POST | `/api/admin/rounds/{round_id}/publish` | 管理员 | 一次完成冻结并发布 |
| POST | `/api/admin/boards/{board_id}/publish` | 管理员 | 发布指定冻结版 |
| POST | `/api/admin/boards/{board_id}/unseal` | 管理员 | 明确解封标签 |
| POST | `/api/admin/boards/{board_id}/invalidate` | 管理员 | 作废旧榜并创建补赛 |
| GET | `/api/admin/boards/{board_id}/trace` | 管理员 | 补赛/旧榜链路和自动校验 |
| GET | `/api/admin/boards/{board_id}/labels` | 管理员/评测员 | 随时读取真值 |

`/api/boards/{board_id}/publish|unseal|invalidate|trace|labels` 也接受管理员令牌作为兼容别名；推荐使用上表的 `/api/admin/...` 规范路径。

## 错误格式

```json
{
  "error": {
    "code": "PREDICTION_MANIFEST_MISMATCH",
    "message": "Prediction set must contain exactly one legal prediction ...",
    "details": {
      "missing": ["S002"],
      "extra": [],
      "duplicates": [],
      "manifest_count": 3,
      "received_count": 2
    }
  }
}
```

常见状态码：

- `400`：JSON、清单、标签或归属参数不合法；
- `401`：管理员或队伍令牌无效；
- `403`：队伍无权进入补赛、榜单未公开或标签未解封；
- `404`：轮次/榜单/队伍结果不存在；
- `409`：轮次已关闭、截止时间已过、空共同样本、无提交、补赛重复有效提交、榜单已失效/已替代等；
- `413`：请求体超过 10 MiB；
- `500`：服务端或评测数据缺失（例如已冻结共同样本缺少真值）。

## 本地数据与复现实验

默认数据库路径由 `--db` 或 `RS_DB` 指定；表结构在首次启动时自动创建。所有时间统一使用 UTC、ISO-8601 微秒并以 `Z` 结尾，因此字符串排序与时间先后一致。

端到端剧本使用临时目录中的 SQLite 和端口 `0` 的真实 `ThreadingHTTPServer`，不会访问外部网络，也不会依赖已安装的第三方包。它通过 HTTP 客户端调用与真实部署相同的路由，因此核对的是实际交付接口，而不是直接调用内部函数。

如果希望保留一次演示数据库，可以启动常驻服务后按上面的 API 顺序操作；`scripts/reproduce_demo.py` 的内存/临时库流程则保证每次运行都可重复且互不污染。

## 测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
python3 -m py_compile src/rs_challenge/*.py scripts/reproduce_demo.py tests/*.py
```

单元测试固定了同一提交时间下 `team_id` 升序、整份拒绝、无效修改不覆盖旧有效预测、空交集禁止发布、补赛资格和一次有效提交等关键不变量；端到端测试运行完整泄漏补赛链路并验证 trace `all_passed=true`。
