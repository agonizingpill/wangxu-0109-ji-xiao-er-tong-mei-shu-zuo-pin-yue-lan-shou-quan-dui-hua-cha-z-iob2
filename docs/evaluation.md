# 权重对照评测（现用 vs 试用）

整理员可以用预先标好正解作品的问句，把一套试用查找权重和线上现用权重放在同一批阅范围里成对比较，看正解进入前三（top-3）的命中率能提高多少。实现位于 `domain/evaluation.py`，排序仍由 `domain/retrieval.py` 的词项模型完成，只是允许注入字段权重。

## 评测规则

1. **预标问句**：每条问句带 `query` 与 `correct_work`（正解作品码），并绑定一个阅览通行码 `pass_code`（也接受 `pass.issue` 返回的原始 `access_pass` 密钥，引擎按哈希解析到通行码），评测时使用该通行码在开跑时刻的授权范围（`permissions.visible_scope`）作为语料；通行码在开跑时已停用或过期会直接报 `eval_pass_unavailable`。
2. **开跑冻结**：创建批次时冻结本批问句清单；首次 `eval.run` 时为每条问句固化一份阅览范围快照（作品 → `work_revision/grant_revision/level`）。开跑之后才补登的判定不在本批，建下一批时才会纳入。
3. **成对计成绩**：同一问句用同一份范围快照分别跑现用权重（批次创建时快照 `retrieval.WEIGHTS`）和试用权重（建批时传入的五字段权重）。一对两边都完成才是 `paired`；复核指标只统计共同完成且仍有效的对。
4. **中断续跑**：每个问句对在独立事务边界落库（`eval_pairs`）。`eval.run` 只挑选 `pending` 对；续跑时已经 `paired` 的对原样沿用，不会重算。可用 `limit` 模拟分批/中断。
5. **撤权作废**：`eval.review` 会先做一致性复核。若某对固化范围与当前授权状态不一致—— guardian 许可被撤销（`consent_revoked`）、通行码被停用（`pass_disabled`）、通行码过期（`pass_expired`）或授权/版本修订变化（`scope_changed`）——则：
   - 用当前存活范围把两边权重重算一遍，结果仅留存在 `recomputed_*` 与复核明细里；
   - 该问句**整对置为 `void`**，从两边的共同样本数和命中率分母中剔除。
   - 作废依据是“该问句的批阅语料曾包含失效作品”，与那幅画是否进过前三无关：即使被撤权的画在原排名里根本没进前三（甚至没被召回），相关对照样作废。
   - 只有范围快照实际包含失效作品的问句受影响；其他通行码/范围的问句继续计分。
6. **复核接口契约**：`eval.review`（以及 HTTP `GET /eval/review?batch=...`）返回 `common_samples`（共同有效成对样本数）和 `current_top3_hit_rate` / `trial_top3_hit_rate`（两边前三命中率，另带 `*_top3_hits` 计数、`pairs` 明细与撤权作废清单）。样本为 0 时命中率为 `null`。

## 数据表

- `eval_labeled_questions`：预标问句登记册（`ref` 唯一）。
- `eval_batches`：批次、试用/现用权重 JSON、状态（`created → running → completed`）与时间戳。
- `eval_questions`：批次冻结的问句与开跑时范围快照及摘要。
- `eval_pairs`：每问句一对的两臂排名 JSON、前三命中标记、完成时间，以及作废原因/时间和重算留痕。

新库由 `domain/schema.sql` 建表；已有库由 `domain/migrations/001_evaluation.sql` 幂等升级。

## 命令（operator / admin）

所有命令都走统一分发，本地 CLI 与 HTTP 等价：

```bash
# 登记一条预标问句（也可用 eval.labels 批量）
python3 -m app --database ./data/local.sqlite3 call eval.label --role operator \
  --body '{"ref":"Q-001","query":"纸星绕环","correct_work":"WORK-ORBIT","pass_code":"PASS-EVAL"}'

# 建批：试用权重必须覆盖 invented_title/display_summary/technique/motif/labels 五个字段
python3 -m app --database ./data/local.sqlite3 call eval.create --role operator \
  --body '{"batch":"EVAL-2026-12-04","trial_weights":{"invented_title":8,
    "display_summary":1,"technique":1,"motif":1,"labels":1},
    "label_refs":["Q-001","Q-002"]}'
# 也可以直接内联 questions（会自动登记为预标问句），或用 labels 数组。

# 开跑；limit 只处理本轮新对，中断后重复同一命令即可续跑
python3 -m app --database ./data/local.sqlite3 call eval.run --role operator \
  --body '{"batch":"EVAL-2026-12-04","limit":50}'

# 复核：触发撤权一致性处理并给出共同样本数与两边前三命中率
python3 -m app --database ./data/local.sqlite3 call eval.review --role operator \
  --body '{"batch":"EVAL-2026-12-04"}'

python3 -m app --database ./data/local.sqlite3 call eval.batches --role operator
python3 -m app --database ./data/local.sqlite3 call eval.detail  --role operator \
  --body '{"batch":"EVAL-2026-12-04"}'
```

命令别名：`eval.batch_create`、`eval.execute`、`eval.recheck`、`eval.report`、`eval.summary`（后三者都执行撤权一致性复核并返回同一份复核报告）、`eval.list`。库函数 `evaluation.build_report` / `evaluation.report` 只做聚合、不触发作废，可供已自行完成对账的调用方使用。

## 单文件规格运行

整理员也可以把整套评测写成一个 JSON 规格，一条命令完成建批（或续跑已有批次）、跑完、复核：

```bash
python3 -m app --database ./data/local.sqlite3 eval --spec ./eval-spec.json
python3 -m domain.evaluation --database ./data/local.sqlite3 --spec ./eval-spec.json
```

规格示例：

```json
{
  "batch": "EVAL-DEMO",
  "trial_weights": {"invented_title": 8, "display_summary": 1, "technique": 1, "motif": 1, "labels": 1},
  "questions": [
    {"ref": "Q1", "query": "蓝纸剪出星轨", "correct_work": "WORK-TARGET", "pass_code": "PASS-EVAL"}
  ]
}
```

## HTTP 复核接口

先 `POST /session`（operator 口令）拿 Bearer 令牌，然后：

```bash
curl -s -H "Authorization: Bearer <token>" \
  "http://127.0.0.1:18708/eval/review?batch=EVAL-DEMO"
# 或走通用命令通道
curl -s -X POST -H "Authorization: Bearer <token>" -H "Content-Type: application/json" \
  -d '{"batch":"EVAL-DEMO"}' http://127.0.0.1:18708/commands/eval.review
```

返回关键字段：

```json
{
  "batch": "EVAL-DEMO",
  "common_samples": 10,
  "current_top3_hits": 6,
  "trial_top3_hits": 9,
  "current_top3_hit_rate": 0.6,
  "trial_top3_hit_rate": 0.9,
  "top3_hit_rate_delta": 0.3,
  "voided_samples": 0,
  "current": {"top3_hits": 6, "top3_hit_rate": 0.6},
  "trial":   {"top3_hits": 9, "top3_hit_rate": 0.9},
  "pairs": [{"ref": "Q1", "status": "paired", "current_rank": ["WORK-…"], "trial_rank": ["WORK-…"]}]
}
```

## 撤权演练

1. 批次跑完并复核，记录两边命中率。
2. 主管对范围内某作品登记 `level:"revoked"` 的新许可事件（或 `pass.disable` 停用通行码）。
3. 再次调用 `eval.review`：包含该作品的问句整对变为 `void`，`common_samples` 下降，两边命中率按剩余共同样本重算；响应 `reconciliation.voided_pairs` 给出每条作废原因、原排名/命中与按当前范围重算的两臂结果。
4. 已作废的对在后续复核中保持作废；新发生的漂移会在下次复核时追加作废。

测试见 `tests/test_evaluation.py`（15 个用例，覆盖权重翻转、成对计数、分块续跑、标签冻结、撤权作废、角色、CLI 与 HTTP）。
