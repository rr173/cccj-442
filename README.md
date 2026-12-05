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
- 器材室登记唯一序列号的采集器、镜头和电池，外箱/内袋可反复拆装、相套与混装；交接以顶层包件或散件为单位、接收方按序列号清单点验，回执可重放查询；
- 器材室→队伍的交接回执即借出凭据，队间转交与混装不改变原借出项；按原回执可查已还/在外编号及当前保管方，部分归还只勾销对应项，再次借出形成新未归还项；
- 召回跟随单件器材，整包含召回件即禁止出库或转队，但仍可拆装、转交无召回包件或把召回件归还器材室；多起召回互不影响，召回与确认并发时按先办妥的一笔判定。

## 快速复现

无需安装第三方依赖。在仓库根目录执行：

```bash
# 端到端启动真实 HTTP 服务（临时端口 + 临时 SQLite），执行完整业务剧本和 144 项断言
bash scripts/run_repro.sh

# 器材交接与召回端到端剧本（124 项断言，含重启持久化与召回/确认竞争）
bash scripts/run_custody.sh

# 或直接运行
PYTHONPATH=src python3 scripts/reproduce_demo.py

# 单元/回归测试（其中三个测试会再次运行端到端剧本）
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

最近一次本地运行结果：

- `scripts/reproduce_demo.py`：`ALL REPRODUCTION CHECKS PASSED: 144 checks`；
- `scripts/reproduce_commissions.py`：`ALL COMMISSION CHECKS PASSED: 134 checks`；
- `scripts/reproduce_defense.py`：`ALL DEFENSE CHECKS PASSED: 68 checks`；
- `scripts/reproduce_custody.py`：`ALL CUSTODY CHECKS PASSED: 124 checks`；
- `unittest`：全部测试通过；
- 榜单核对报告写入 `data/reproduction-report.json`，委托核对报告写入 `data/commission-report.json`，答辩排程核对报告写入 `data/defense-report.json`，器材交接核对报告写入 `data/custody-report.json`。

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
  locks.py          按数据库路径共享的进程锁（跨服务串行化写操作）
  service.py        全部领域规则、事务、冻结、发布、泄漏补赛和 trace
  repro_service.py  独立复现委托：学校/实验室、共用机时预算、委托、派单、报结与结论
  defense_solver.py 答辩排程纯求解：二分图匹配与两阶段鲁棒回溯
  defense_service.py 答辩事件、档期、占用护栏、两批确认与队伍通知
  custody_service.py 器材登记、箱袋拆装、交接点验、借出凭据、归还勾销与召回
  challenge_board_factory.py 测试/剧本构造确定性已发布榜的辅助
  server.py         stdlib ThreadingHTTPServer 路由与 JSON 处理
  http_harness.py   测试/复现脚本使用的 HTTP 客户端和临时服务器夹具
scripts/
  reproduce_demo.py        端到端可复现核对剧本（144 项断言）
  reproduce_commissions.py 复现委托端到端核对剧本（134 项断言）
  reproduce_defense.py     答辩排程端到端核对剧本（68 项断言）
  reproduce_custody.py     器材交接/借出/召回端到端核对剧本（124 项断言）
  run_repro.sh             运行复现剧本
  run_commissions.sh       运行委托核对剧本
  run_defense.sh           运行答辩排程核对剧本
  run_custody.sh           运行器材交接核对剧本
  run_server.sh            启动后端
tests/
  test_rules.py     清单校验、时间/队号排序、空交集、补赛资格单元测试
  test_reproduction_script.py
  test_commissions.py 委托/预算/派单/报结/失效单元测试
  test_commission_script.py
  test_defense_solver.py  答辩二分图匹配与鲁棒回溯单元测试
  test_defense_service.py 答辩事件/占用/确认/通知服务规则单元测试
  test_defense_http.py    答辩 HTTP 路由、鉴权与端到端快乐路径
  test_defense_script.py
  test_custody_service.py 器材保管/拆装/交接/借出/召回服务规则单元测试
  test_custody_http.py    器材 HTTP 路由、鉴权与端到端快乐路径
  test_custody_script.py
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

## 独立复现委托服务（外部实验室）

榜单公布后，联盟可委托两所**不同学校**的实验室各自独立重跑某队实验，确认能否得到与上榜时完全一致的预测。该服务与榜单服务共用同一个 SQLite 文件，不执行任何模型；外部实验室通过本地 HTTP 客户端模拟。实现位于 `src/rs_challenge/repro_service.py`。

### 1. 身份、预算与委托

```bash
# 登记学校与实验室（实验室 = 独立身份，必须归属某所学校）
curl -X POST http://127.0.0.1:8000/api/admin/reproduction/schools \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN" \
  -d '{"school_id":"school-north","name":"北方遥感学校"}'

curl -X POST http://127.0.0.1:8000/api/admin/reproduction/labs \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN" \
  -d '{"lab_id":"lab-alpha","school_id":"school-north","name":"Alpha 实验室","token":"lab-alpha-token"}'

# 设定所有委托共用的整数分钟机时预算；可在后续调整
curl -X PUT http://127.0.0.1:8000/api/admin/reproduction/budget \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN" \
  -d '{"total_minutes":100}'

# 为已公开且有效的榜版、上榜队和材料版本开立委托
curl -X POST http://127.0.0.1:8000/api/admin/reproduction/mandates \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN" \
  -d '{
    "board_id":"<board_id>",
    "team_id":"team-alpha",
    "materials_version":"v1",
    "per_dispatch_cap_minutes":20,
    "request_id":"req-mandate-1"
  }'
```

- 委托只接受 `published` 榜版；榜版已 `invalidated` 时返回 `409 BOARD_INVALIDATED`。委托固定 `per_dispatch_cap_minutes`（单次机时上限，正整数）；
- 比较基准是该榜 `board_scores` 中保存的提交在**公开目标清单**（`common_sample_ids`）上的预测快照；同一 `(board, team, materials_version)` 只能有一个委托；
- 材料未显式给出时，快照该轮公开材料（特征字段与训练样本、含公开训练标签），不含真值或参考预测。

### 2. 派单与实验室可见范围

```bash
# 派单给指定实验室，并设定有效期（deadline 或 deadline_minutes，二者只能给一个）
curl -X POST http://127.0.0.1:8000/api/admin/reproduction/mandates/<mandate_id>/dispatches \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN" \
  -d '{"lab_id":"lab-alpha","deadline_minutes":30,"request_id":"req-dispatch-1"}'

# 实验室只看到派给自己的委托材料与公开目标编号列表
curl -s http://127.0.0.1:8000/api/lab/dispatches \
  -H "Authorization: Bearer lab-alpha-token"
curl -s http://127.0.0.1:8000/api/lab/dispatches/<dispatch_id> \
  -H "Authorization: Bearer lab-alpha-token"
```

- 每笔委托**同时只能有一次可交付的派单**：在旧派单未报结且期限未到时再次派单返回 `409 ACTIVE_DISPATCH_EXISTS`；
- 每次派单按单次上限**预留**机时（`reserved_minutes` 恒等于该委托的 `per_dispatch_cap_minutes`）；可用机时不足时返回 `409 INSUFFICIENT_REPRODUCTION_BUDGET`；
- 期限已过但原实验室未报结时，组织者可以改派；**原派单预留继续占用预算直至原实验室报结**；
- 实验室接口不返回参考预测、真值、其他实验室的回报或其他委托的材料；读取他人派单返回 `403 DISPATCH_NOT_ASSIGNED_TO_LAB`。

### 3. 报结：实际耗时与完整预测

```bash
# 交付完整预测 + 实际耗时
curl -X POST http://127.0.0.1:8000/api/lab/dispatches/<dispatch_id>/report \
  -H "Authorization: Bearer lab-alpha-token" \
  -d '{"elapsed_minutes":12,"predictions":{"S1":0,"S2":1},"request_id":"req-report-1"}'

# 或只报耗时并声明未产出
curl -X POST http://127.0.0.1:8000/api/lab/dispatches/<dispatch_id>/report \
  -H "Authorization: Bearer lab-alpha-token" \
  -d '{"elapsed_minutes":3,"produced":false}'
```

- 耗时是整数分钟，允许 `0`，不得超过该派单预留上限（否则 `400 MINUTES_EXCEED_DISPATCH_CAP`）；每次派单只有一次有效报结（重复报结 `409 DISPATCH_ALREADY_REPORTED`）；
- 完整预测按该榜公开目标清单校验：缺项、多项、重复或非法标签整份拒绝，且**不消耗**该派单的报结机会；
- 成功报结按**实际耗时**扣账并释放剩余预留；
- 报结晚到（以服务端处理时间判断是否到期）仍按原派单扣账，但预测 `prediction_usable=false`、`ignored_reason="late"`，不参与复现结论，也不会替换后来的派单。

### 4. 复现结论

- 有效期内交付完整合法预测，逐目标编号与委托所据的基准比较；
- **任何**有效回报与基准不同（任一目标编号不一致）即结案 `not_reproduced`，结论记录 `mismatch_sample_ids`；
- **两所不同学校**各交一份与基准完全相同的有效回报才结案 `reproduced`；每所学校至多贡献一次有效预测结果，同校第二份有效报告仍照常扣账但不计入（`counted_for_conclusion=false`），未产出报结可继续派单；
- 结论写入 `conclusion`（含规则、计入的 report/dispatch/lab/school），榜单本身不被改动。

### 5. 榜版失效

榜版失效后：停止针对它开新委托（`409 BOARD_INVALIDATED`）、派单（`409 BOARD_INVALIDATED`）及**采信新预测**；但旧派单的机时报结仍被接受并扣账（`prediction_usable=false`、`ignored_reason="board_invalidated"`）。已完成委托保留原结论及依据，接口返回 `board_invalidated=true`、失效时间与原因。

### 6. 机时账与追踪

```bash
curl -s http://127.0.0.1:8000/api/admin/reproduction/budget \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN"
# {total_minutes, spent_minutes, reserved_minutes, available_minutes,
#  reservations:[{dispatch_id, mandate_id, lab_id, reserved_minutes, deadline,
#                 expired_unreported}], consumptions:[{dispatch_id, elapsed_minutes, ...}]}

curl -s http://127.0.0.1:8000/api/admin/reproduction/mandates/<mandate_id>/trace \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN"
# {mandate, events, checks:{at_most_one_active_dispatch,
#   at_most_one_unreported_open_dispatch, every_dispatch_reserved_the_cap,
#   every_settled_dispatch_charged_actual_minutes, no_charge_without_settlement,
#   charged_minutes_within_cap, charges_sum_to_mandate_reports,
#   completed_mandate_retains_conclusion_and_basis, all_passed, ...}}
```

`available = total - spent - reserved`（`reserved` 为所有未报结派单的预留之和）；组织者可经 `GET /api/admin/reproduction/dispatches?mandate_id=`、`GET /api/admin/reproduction/dispatches/{id}` 与 `GET /api/admin/reproduction/reports?mandate_id=` 追查每一次派单和扣账。

### 7. 重试与并发

- 开立、派单、报结都接受可选 `request_id`：同一身份用同一 `request_id` 且内容相同，返回**原始结果**（含原始状态码）；同号改内容返回 `409 IDEMPOTENCY_KEY_REUSED`；
- 重试查找发生在任何时效/状态检查之前，因此派单报结后再用原请求重放仍得到原派单；
- 所有写操作在服务锁 + `BEGIN IMMEDIATE` 内串行化；到期判断、预留、榜版状态检查都以事务内取样的服务端 UTC 时间为准，并发派单最终只有一个 `201`，其余为 `409 ACTIVE_DISPATCH_EXISTS`，结果可对应某个先后顺序；
- 全部状态（学校、实验室、预算、委托、派单、报结、幂等记录、事件）持久化于 SQLite，服务重启后可继续报结、查询与追踪。

### 8. 复跑

```bash
# 端到端：真实 HTTP 服务（临时端口 + 临时 SQLite）、四实验室/三学校、预算、
# 幂等重试、失联改派后原回报晚到、预算不足、并发派单、榜版失效时旧派单报结、
# 重启后继续结账；共 134 项断言
bash scripts/run_commissions.sh

# 单元/回归测试（含本剧本再次运行）
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

结构化核对报告写入 `data/commission-report.json`。

## 现场答辩排程（两批通知的鲁棒保障）

现场答辩通知分两批：第一批参赛队拿到教室与时间后立即安排出行，而第二批的预选榜此时尚未公布。本服务让主办方在**发出第一批通知时**就保证：无论第二批最终出现哪种已登记的可能名单，余下档期都排得满。实现位于 `src/rs_challenge/defense_service.py`（领域规则与事务）、`src/rs_challenge/defense_solver.py`（纯组合求解）与 `src/rs_challenge/locks.py`（跨服务共享锁）。

### 1. 数据模型与限额

- 一场**答辩事件**登记早、晚两个预选轮次、每批各取榜首多少队（`first_quota`/`second_quota`）；
- **档期**有教室与起止时间；同一教室的档期互不重叠，每个档期整场只接待一队；
- 为每队维护**可用档期集合**；只有自己可用、且未被教学活动占用或已发通知锁定的档期才能排给该队；
- **名单组合**给出一份第一批名单与一份第二批名单，两批不重复、人数分别等于配置名额；不同组合可共享同一第一批名单而对应不同第二批名单。系统只保障显式登记的组合；
- 限额：单事件至多 24 个档期、16 个组合，每个组合两批合计至多 8 队。

### 2. 启用：两阶段可排性证明

```bash
curl -X POST http://127.0.0.1:8000/api/admin/defense/events \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN" -d '{
    "event_id":"defense-day","title":"遥感挑战现场答辩",
    "early_round_id":"round-early","late_round_id":"round-late",
    "first_quota":2,"second_quota":2}'

curl -X PUT http://127.0.0.1:8000/api/admin/defense/events/defense-day/slots \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN" -d '{"slots":[
    {"slot_id":"s1","room":"R1","start_at":"2026-12-20T09:00:00Z","end_at":"2026-12-20T09:30:00Z"},
    {"slot_id":"s2","room":"R1","start_at":"2026-12-20T09:30:00Z","end_at":"2026-12-20T10:00:00Z"}]}'

curl -X PUT http://127.0.0.1:8000/api/admin/defense/events/defense-day/team-slots \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN" -d '{"entries":[
    {"team_id":"team-a","slot_ids":["s1","s2"]}]}'

curl -X POST http://127.0.0.1:8000/api/admin/defense/events/defense-day/combinations \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN" -d '{
    "combo_id":"c1","first_teams":["team-a","team-b"],
    "second_teams":["team-d","team-e"]}'

curl -X POST http://127.0.0.1:8000/api/admin/defense/events/defense-day/activate \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN"
```

启用时对每个**不同的第一批名单**调用鲁棒回溯求解器 `robust_first_assignment`：找出一套第一批具体排法，使与它配对的**每一种**第二批名单都能在剩余档期上得到互不撞档的完整匹配（Kuhn 增广路二分图匹配）。只要有一个第一批名单找不到这样的排法，就返回 `409 DEFENSE_INFEASIBLE`，事件保持草稿态、不产生任何变更。求解是确定性的（最少可选队优先、档期排序），对 24 档期/8 队的规模足够快。

### 3. 教学活动占用与释放

```bash
# 占用（批量，全有或全无）
curl -X POST http://127.0.0.1:8000/api/admin/defense/occupancies \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN" -d '{
    "event_id":"defense-day","slot_ids":["s6"],
    "purpose":"研究生答辩借用","reference":"REF-1"}'
# 释放
curl -X POST http://127.0.0.1:8000/api/admin/defense/occupancies/release \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN" -d '{"slot_ids":["s6"]}'
# 按占用记录查询（含已释放历史）
curl -s "http://127.0.0.1:8000/api/admin/defense/events/defense-day/occupancies" \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN"
```

启用后，借用空档仍被允许，但下列情况明确拒绝且不留部分占用：

- 碰到**已发通知**锁定的档期：`409 SLOT_COMMITTED_NOTIFICATION`；
- 档期已被其他教学活动占用：`409 SLOT_ALREADY_OCCUPIED`；
- 会令任何**仍须保障的组合**无法排满：`409 OCCUPANCY_BREAKS_GUARANTEE`。第一批确认后，保障集合自动收缩为与已确认第一批配对的那些第二批名单。

### 4. 两批确认与通知承诺

每批只能确认一次，且各引用对应预选轮次的一张**当前有效公开榜**（`published`；补赛轮的榜按轮次血缘同样认可），按榜上名次取前 N 队。

```bash
# 第一批：发出每队具体档期，并保证该名单下每种仍可能的第二批都能排满
curl -X POST http://127.0.0.1:8000/api/admin/defense/events/defense-day/confirm-first \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN" -d '{"board_id":"<early-board-id>"}'
# 第二批：仅接受与已确认第一批配对的名单组合
curl -X POST http://127.0.0.1:8000/api/admin/defense/events/defense-day/confirm-second \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN" -d '{"board_id":"<late-board-id>"}'
```

确认失败的情形（均保持原安排不变）：

- 榜不存在或不是有效公开榜：`BOARD_NOT_FOUND` / `409 BOARD_NOT_VALID_PUBLIC`；
- 榜不属于配置的早/晚预选轮（含补赛血缘）：`409 BOARD_WRONG_ROUND`；
- 榜上有名队数不足名额：`409 BOARD_QUOTA_INSUFFICIENT`；
- 按名次取出的名单不在适用组合内：`409 ROSTER_NOT_IN_COMBINATIONS`；
- 当前占用下找不到满足全部配对第二批的鲁棒排法：`409 FIRST_BATCH_UNSCHEDULABLE` / `SECOND_BATCH_UNSCHEDULABLE`；
- 每批重复确认：`409 EVENT_STATE_CONFLICT`。

**已发通知即承诺**：通知写入后档期固定，即使所依据的预选榜之后被作废旧失效，通知与档期仍照常保留（`defense_notifications` 不随榜状态级联变化）。未发通知的队伍可以改排；系统不要求在多个可行安排间排序择优。

### 5. 队伍查询、并发与持久化

```bash
curl -s http://127.0.0.1:8000/api/team/defense/notifications \
  -H "Authorization: Bearer <team-token>"
```

队伍用**现有身份令牌**查询，只能看到自己的到场通知（教室、起止时间、批次、依据榜、发送时间）。

- 所有写操作在「按数据库路径共享的进程锁 + `BEGIN IMMEDIATE`」内串行化，因此名单确认与教室占用并发时，结果对应某个完整先后顺序；失败操作整体回滚，不留下部分占用或通知。唯一约束竞争也会被翻译成 `409 SLOT_NO_LONGER_FREE` 而非 500。
- 全部状态（事件、档期、可用性、组合、占用、通知、日志）持久化于 SQLite，服务重启后沿用原安排与已发通知。
- 事件状态机：`draft → active → first_confirmed → completed`。档期、可用性与组合只在 `draft` 态可改；启用后只允许占用/释放档期与确认批次。

### 6. 复跑

```bash
# 端到端：真实 HTTP 服务（临时端口 + 临时 SQLite）、无解拒绝、占用护栏、
# 两批确认、失效榜保留通知、重启持久化、并发竞争；共 68 项断言
bash scripts/run_defense.sh

# 单元/回归测试（纯求解器、服务规则、HTTP 路由鉴权，含本剧本再次运行）
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

结构化核对报告写入 `data/defense-report.json`。

## 器材交接、借出凭据与召回（外业装备流转）

外业队伍把联盟借出的采集器、镜头和电池装箱，外箱与内袋反复拆装，不同借单的器材也会混装进同一箱，队伍之间还会直接转交下一站要用的器材。本服务让器材室按实物序列号盘点归还情况，并知道召回该找哪支队。实现位于 `src/rs_challenge/custody_service.py`，与其他服务共用同一个 SQLite 文件和进程锁。

### 1. 登记器材与建立箱袋

管理员登记带唯一序列号的器材，登记后全部默认在器材室（保管方 `room`）：

```bash
curl -X POST http://127.0.0.1:8000/api/admin/equipment \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"serial_no":"COL-1","kind":"collector","name":"多光谱采集器1号"}'
```

器材室和队伍都能为**自己保管**的器材建立有编号的箱或袋（容器）。管理员令牌代表器材室，队伍用现有队伍令牌：

```bash
# 器材室建外箱
curl -X POST http://127.0.0.1:8000/api/inventory/containers \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN" \
  -d '{"container_id":"outer","name":"外箱A"}'
# 队伍建自己的袋子
curl -X POST http://127.0.0.1:8000/api/inventory/containers \
  -H "Authorization: Bearer <team-token>" \
  -d '{"container_id":"team-a-bag","name":"A队内袋"}'
```

### 2. 装箱、拆箱与重装

```bash
# 把散件装入箱；把内袋装入外箱（箱袋可相套）
curl -X POST http://127.0.0.1:8000/api/inventory/pack \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN" \
  -d '{"item_kind":"equipment","item_id":"COL-1","container_id":"outer"}'
curl -X POST http://127.0.0.1:8000/api/inventory/pack \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN" \
  -d '{"item_kind":"container","item_id":"inner","container_id":"outer"}'
# 拆成独立包件或散件
curl -X POST http://127.0.0.1:8000/api/inventory/unpack \
  -H "Authorization: Bearer <team-token>" \
  -d '{"item_kind":"equipment","item_id":"COL-1"}'
```

规则：

- 拆装**不改变保管方**；只能重装自己保管范围内的器材和容器，越权返回 `403 NOT_YOUR_CUSTODY`；
- 每件器材、每个容器同时只有一个直接上层；不能把容器装进自身或其后代（`409 CONTAINER_CYCLE`），嵌套最多 32 层；
- 非顶层器材不能直接发起交接（`409 NOT_TOP_LEVEL`），需先拆开；
- 对一个**已发起未确认**交接的对象做任何拆装，都会立即把该交接置为 `invalid`；即使后来恢复原样也不能再确认（确认时报 `409 HANDOVER_STALE`）。拆装与该交接无关的包件不影响它。

### 3. 发起交接与接收方点验确认

一次交接以一个**未装入其他箱袋的完整包件**或**一件散件**为单位。交出方发起，只有指定接收方能确认：

```bash
# 器材室把整箱交给 team-a
curl -X POST http://127.0.0.1:8000/api/inventory/handovers \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN" \
  -d '{"item_kind":"container","item_id":"outer","to_custodian":"team-a",
       "handover_id":"hv-1","note":"外箱整包交A队"}'

# 接收方点验：序列号清单必须与交接清单完全一致
curl -X POST http://127.0.0.1:8000/api/inventory/handovers/hv-1/confirm \
  -H "Authorization: Bearer <team-a-token>" \
  -d '{"checked_serials":["COL-1","COL-2","LENS-1"]}'
```

- 确认前器材仍归交出方保管；发起交接不禁止继续拆装或发起其他交接；
- 非指定接收方确认 → `403 NOT_DESIGNATED_RECEIVER`；点验序列号与清单不一致 → `409 CHECK_MANIFEST_MISMATCH`，且不发生任何易手；
- 确认成功时，整份实物清单与其中的箱袋在一个事务内一起易手，并生成可查询的**点验回执**（含 `manifest_serials`、`container_ids`、`checked_serials`、双方与时间）；
- 同一接收方重试已成功的确认返回**同一回执**（HTTP 200，`idempotent_retry=true`）；
- 重启后仍可确认尚有效的交接，双方仍能查询历史回执。

### 4. 借出凭据、盘点与部分归还

器材室交给队伍的那次交接回执就是该批器材的**借出凭据**：确认时为每个序列号建立一条未归还（`out`）借出项，挂在该回执上。

```bash
# 按原借出回执查哪些编号已还、哪些仍在外、当前由谁保管
curl -s "http://127.0.0.1:8000/api/admin/receipts/<receipt_id>/loan-status" \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN"
# {
#   "receipt_id": "...", "loan_receipt": true,
#   "manifest_serials": ["COL-1","COL-2","LENS-1"],
#   "returned_serials": ["COL-1"],
#   "outstanding_serials": ["COL-2","LENS-1"],
#   "current_holders": {"COL-2":"team-b","LENS-1":"team-b"}
# }
```

- 队间转交和混装**不改变**每件器材的原借出回执；`current_holders` 会反映实物当前在哪支队；
- 归还部分器材时，先拆成独立包件/散件再交回器材室；器材室确认收回时**只勾销该件**对应的未归还项，同一回执下其他编号仍在外；
- 已还器材再次借出会生成**新的回执和新的未归还项**，旧回执保持已还记录；
- 器材已在器材室、仅需台面上登记归还时，管理员可调用 `POST /api/admin/returns`（器材不在室则 `409 EQUIPMENT_NOT_IN_ROOM`，改走交接确认）。

### 5. 召回

召回跟随单件器材，管理员可登记或解除；同一器材可同时属于多起召回，解除一项不影响其他生效召回：

```bash
curl -X POST http://127.0.0.1:8000/api/admin/recalls \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN" \
  -d '{"serial_no":"LENS-1","recall_id":"rec-1","reason":"镜头批次召回"}'
curl -X POST http://127.0.0.1:8000/api/admin/recalls/rec-1/release \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN"
# 按实物编号查现保管方和生效召回
curl -s http://127.0.0.1:8000/api/admin/equipment/LENS-1 \
  -H "Authorization: Bearer $RS_ADMIN_TOKEN"
```

- 整包中有任意一件处于召回中，就**不能确认该包从器材室借出或转交给别队**（`409 RECALL_BLOCKS_HANDOVER`）；
- 仍可正常拆装、转交不含召回件的包件，或把召回件**归还器材室**（归还方向永不拦截）；已有交接回执继续有效；
- 队伍在自己的持有清单 `GET /api/inventory/holdings` 中能看到 `recalled_serials`，即本队须归还的召回件；
- 器材室可能在队伍点验时刚登记召回。所有写操作都在进程锁 + `BEGIN IMMEDIATE` 内串行化：若召回先办妥，整箱留在交出方、确认被拒；若先确认易手，召回就出现在接收方的持有清单上。拆装与确认相撞也按先办妥的一笔判定，盘点只能看到交接前或交接后的完整状态。

### 6. 身份与可见范围

- 管理员令牌（器材室）与队伍令牌都可访问 `/api/inventory/...`；管理员解析为保管方 `room`，队伍令牌解析为对应队伍；
- 登记器材、登记/解除召回、全部借出项与全量事件日志仅管理员可用（`/api/admin/...`，否则 `401 ADMIN_AUTH_REQUIRED`）；
- 队伍只能看到自己作为交出方或接收方的交接、自己保管的器材/容器，以及其中须归还的召回件；访问他人交接/回执返回 `403 NOT_A_HANDOVER_PARTY`。

### 7. 复跑

```bash
# 端到端：真实 HTTP 服务（临时端口 + 临时 SQLite）、嵌套箱袋、交接失效与恢复无效、
# 点验回执幂等、队间转交保留原借出凭据、部分归还、多召回独立解除、
# 召回/确认竞争、重启后继续确认；共 124 项断言
bash scripts/run_custody.sh
```

结构化核对报告写入 `data/custody-report.json`。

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
| POST | `/api/admin/reproduction/schools` | 管理员 | 登记学校 |
| GET | `/api/admin/reproduction/schools` | 管理员 | 学校列表 |
| POST | `/api/admin/reproduction/labs` | 管理员 | 登记实验室及其所属学校 |
| GET | `/api/admin/reproduction/labs` | 管理员 | 实验室列表 |
| PUT | `/api/admin/reproduction/budget` | 管理员 | 设定共用整数分钟预算 |
| GET | `/api/admin/reproduction/budget` | 管理员 | 可用/待结预留/已耗用机时及逐派单明细 |
| POST | `/api/admin/reproduction/mandates` | 管理员 | 开立复现委托（支持 `request_id`） |
| GET | `/api/admin/reproduction/mandates?board_id=` | 管理员 | 委托列表（含依据） |
| GET | `/api/admin/reproduction/mandates/{mandate_id}` | 管理员 | 委托详情、派单、报结、结论 |
| POST | `/api/admin/reproduction/mandates/{id}/dispatches` | 管理员 | 派单并预留单次上限（支持 `request_id`） |
| GET | `/api/admin/reproduction/mandates/{id}/dispatches` | 管理员 | 该委托的派单历史 |
| GET | `/api/admin/reproduction/mandates/{id}/trace` | 管理员 | 机时/派单/结论核对 |
| GET | `/api/admin/reproduction/dispatches?mandate_id=` | 管理员 | 全部派单（可过滤） |
| GET | `/api/admin/reproduction/dispatches/{dispatch_id}` | 管理员 | 单个派单明细 |
| GET | `/api/admin/reproduction/reports?mandate_id=&lab_id=` | 管理员 | 报结明细 |
| GET | `/api/lab/dispatches` | 实验室 | 派给自己的委托材料与公开目标清单 |
| GET | `/api/lab/dispatches/{dispatch_id}` | 实验室 | 单个派单（校验归属） |
| POST | `/api/lab/dispatches/{dispatch_id}/report` | 实验室 | 报结耗时与完整预测/未产出（支持 `request_id`） |
| GET | `/api/lab/reports` | 实验室 | 自己的报结历史 |
| POST | `/api/admin/defense/events` | 管理员 | 登记一场答辩（早/晚预选轮、两批名额） |
| GET | `/api/admin/defense/events` | 管理员 | 答辩事件列表 |
| GET | `/api/admin/defense/events/{event_id}` | 管理员 | 事件详情（档期、组合、占用、通知） |
| PUT | `/api/admin/defense/events/{event_id}/slots` | 管理员 | 维护教室档期（草稿态整体替换） |
| PUT | `/api/admin/defense/events/{event_id}/team-slots` | 管理员 | 维护各队可用档期（草稿态整体替换） |
| GET | `/api/admin/defense/events/{event_id}/team-slots` | 管理员 | 查看各队可用档期 |
| POST | `/api/admin/defense/events/{event_id}/combinations` | 管理员 | 登记一个须保障的名单组合 |
| POST | `/api/admin/defense/events/{event_id}/activate` | 管理员 | 启用并做两阶段可排性证明，无解则拒绝 |
| GET | `/api/admin/defense/events/{event_id}/occupancies` | 管理员 | 按占用记录查询（`active_only=true` 只看生效中） |
| POST | `/api/admin/defense/occupancies` | 管理员 | 教学活动占用档期（受通知与保障约束） |
| POST | `/api/admin/defense/occupancies/release` | 管理员 | 释放教学活动占用 |
| POST | `/api/admin/defense/events/{event_id}/confirm-first` | 管理员 | 凭有效公开榜确认第一批并发通知 |
| POST | `/api/admin/defense/events/{event_id}/confirm-second` | 管理员 | 凭配对组合确认第二批并发通知 |
| GET | `/api/admin/defense/events/{event_id}/notifications` | 管理员 | 该事件全部已发通知 |
| GET | `/api/admin/defense/events/{event_id}/log` | 管理员 | 事件生命周期日志 |
| GET | `/api/team/defense/notifications` | 队伍 | 用现有身份查询自己的到场通知 |
| POST | `/api/admin/equipment` | 管理员 | 登记唯一序列号器材（初始在器材室） |
| GET | `/api/admin/equipment` | 管理员 | 全部器材（可按 `custodian=` 过滤） |
| GET | `/api/admin/equipment/{serial_no}` | 管理员 | 实物编号详情：现保管方、生效召回、未归还借出项 |
| POST | `/api/admin/recalls` | 管理员 | 登记召回 |
| POST | `/api/admin/recalls/{recall_id}/release` | 管理员 | 解除一项召回（不影响其他生效召回） |
| GET | `/api/admin/recalls?serial_no=&active_only=` | 管理员 | 召回列表 |
| GET | `/api/admin/loans?receipt_id=` | 管理员 | 借出项台账（可按借出回执过滤） |
| GET | `/api/admin/receipts/{receipt_id}/loan-status` | 管理员 | 按原借出回执查已还/在外编号及现保管方 |
| POST | `/api/admin/returns` | 管理员 | 台面登记已在器材室的器材归还 |
| GET | `/api/admin/inventory-events?limit=` | 管理员 | 器材流转审计事件日志 |
| POST | `/api/inventory/containers` | 器材室/队伍 | 建立自己保管的箱或袋 |
| GET | `/api/inventory/containers` | 器材室/队伍 | 自己保管的箱袋列表 |
| GET | `/api/inventory/containers/{container_id}` | 器材室/队伍 | 箱袋详情与直接内容 |
| POST | `/api/inventory/pack` | 器材室/队伍 | 装入（仅自己保管范围，防自套/后代环） |
| POST | `/api/inventory/unpack` | 器材室/队伍 | 拆出为独立包件或散件 |
| POST | `/api/inventory/handovers` | 器材室/队伍 | 交出方发起顶层包件/散件交接 |
| GET | `/api/inventory/handovers` | 器材室/队伍 | 交接列表（队伍仅见自己参与的） |
| GET | `/api/inventory/handovers/{handover_id}` | 交接双方 | 交接详情与状态 |
| POST | `/api/inventory/handovers/{handover_id}/confirm` | 指定接收方 | 点验确认易手并生成回执（可幂等重试） |
| GET | `/api/inventory/receipts/{receipt_id}` | 交接双方 | 查询点验回执 |
| GET | `/api/inventory/holdings` | 器材室/队伍 | 持有清单（含嵌套树、散件、召回件） |
| GET | `/api/inventory/equipment` | 器材室/队伍 | 自己保管的器材 |
| GET | `/api/inventory/equipment/{serial_no}` | 器材室/队伍 | 自己保管器材的详情 |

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
- `409`（答辩排程）：`DEFENSE_INFEASIBLE`（启用无解）、`OCCUPANCY_BREAKS_GUARANTEE`（占用破坏保障）、`SLOT_COMMITTED_NOTIFICATION`（撞已发通知）、`SLOT_ALREADY_OCCUPIED`、`SLOT_NO_LONGER_FREE`（并发竞争）、`EVENT_STATE_CONFLICT`（批次重复确认/状态不符）、`BOARD_NOT_VALID_PUBLIC`、`BOARD_WRONG_ROUND`、`BOARD_QUOTA_INSUFFICIENT`、`ROSTER_NOT_IN_COMBINATIONS`、`FIRST_BATCH_UNSCHEDULABLE`、`SECOND_BATCH_UNSCHEDULABLE`、`DUPLICATE_COMBINATION`、`SLOT_OVERLAP`；
- `409`（器材交接/召回）：`NOT_TOP_LEVEL`（非顶层包件/散件不能交接）、`CONTAINER_CYCLE`（装入自身或后代）、`ALREADY_PACKED`/`NOT_PACKED`、`NOT_YOUR_CUSTODY`/`NOT_A_HANDOVER_PARTY`（越权，HTTP 403）、`NOT_DESIGNATED_RECEIVER`（非指定接收方，HTTP 403）、`HANDOVER_STALE`（对象被移动/拆装/转手，恢复原样也不可确认）、`HANDOVER_NOT_PENDING`、`CHECK_MANIFEST_MISMATCH`（点验序列号与清单不符）、`RECALL_BLOCKS_HANDOVER`（包含召回件，禁止出库/转队）、`RECALL_NOT_ACTIVE`、`EQUIPMENT_NOT_IN_ROOM`、`EQUIPMENT_ALREADY_EXISTS`/`CONTAINER_ALREADY_EXISTS`/`HANDOVER_ALREADY_EXISTS`/`RECALL_ALREADY_EXISTS`；
- `413`：请求体超过 10 MiB；
- `500`：服务端或评测数据缺失（例如已冻结共同样本缺少真值）。

## 本地数据与复现实验

默认数据库路径由 `--db` 或 `RS_DB` 指定；表结构在首次启动时自动创建。所有时间统一使用 UTC、ISO-8601 微秒并以 `Z` 结尾，因此字符串排序与时间先后一致。

端到端剧本使用临时目录中的 SQLite 和端口 `0` 的真实 `ThreadingHTTPServer`，不会访问外部网络，也不会依赖已安装的第三方包。它通过 HTTP 客户端调用与真实部署相同的路由，因此核对的是实际交付接口，而不是直接调用内部函数。

如果希望保留一次演示数据库，可以启动常驻服务后按上面的 API 顺序操作；`scripts/reproduce_demo.py` 的内存/临时库流程则保证每次运行都可重复且互不污染。

## 测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
python3 -m py_compile src/rs_challenge/*.py scripts/reproduce_*.py tests/*.py app.py
bash scripts/run_custody.sh   # 器材交接/召回端到端（124 项断言）
```

单元测试固定了同一提交时间下 `team_id` 升序、整份拒绝、无效修改不覆盖旧有效预测、空交集禁止发布、补赛资格和一次有效提交等关键不变量；端到端测试运行完整泄漏补赛链路并验证 trace `all_passed=true`。器材部分的单元/HTTP 测试固定了拆装不改保管方、嵌套包件原子易手、待确认交接被改动后永久失效（恢复原样也不复活）、点验清单不符整份拒绝、确认回执幂等、队间转交保留原借出凭据、部分归还只勾销对应项、多召回独立解除以及召回与确认并发的单顺序判定等不变量。
