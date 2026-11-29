# SDLC Harness

SDLC Harness là lớp **điều khiển workflow** trong đồ án Agent Harness hỗ trợ chuyển giao ngữ cảnh trong quy trình
phát triển phần mềm. Harness nhận một use case, rồi đưa nó qua các bước Requirement → Design → Plan → Code. Ở mỗi
bước, Harness giữ state, artifact, checkpoint của owner, và kiểm bằng máy mọi thứ quyết định được mà không cần hiểu
nghĩa câu chữ. Phần việc viết, thiết kế và code do các coding agent CLI làm (worker).

```text
Niko_Agent    = conversational control: Telegram, hiểu intent, đọc status, hỏi owner, báo kết quả
SDLC_Harness  = workflow execution: state, artifact, checkpoint, gate máy, worktree, merge queue, số đo
Worker        = OpenCode CLI (DeepSeek) cho Phase 1-3, Codex CLI cho Phase 4
Target repo   = repo sản phẩm mà run sửa, mỗi run có worktree riêng (hiện là SDLC_Target_Conduit)
```

## Hai hệ trong repo

| Hệ | Là gì | Trạng thái |
| --- | --- | --- |
| **H-OC** (Harness + OpenCode/Codex) | Harness điều khiển, worker CLI làm việc | **Hệ chính.** Mọi run mới ở chế độ `deepseek` đều đi luồng này |
| **H-API** (Harness tự gọi API) | Harness tự chạy vòng tool-call qua DeepSeek API ở mọi vai (Designer graph, Developer, Validator, browser lanes, publication) | **Legacy.** Chỉ còn để đọc các run cũ, chạy chế độ `fake`, và làm baseline thí nghiệm. Đang lên kế hoạch khai tử: `docs/maintenance/2026-11-29-h-api-retirement-plan.md` (tài liệu local) |

Phần dưới đây mô tả H-OC. H-API vẫn chạy được, nhưng không nhận tính năng mới.

## Luồng H-OC

```text
use case (fixture / Jira)
  Phase 1  Requirement   flow markdown_first_v3   OpenCode: Refiner (deepseek-flash) + Reviewer (deepseek-v4-pro)
           Refiner viết requirements-draft.md (UC-n, AC-n, IMP-n, Q-n) -> Harness kiểm khung -> Reviewer
           -> owner trả lời câu hỏi MỘT lượt -> Refiner đưa câu trả lời vào -> review lại -> requirement_trace_v1
           -> checkpoint Requirement (owner duyệt)
  Phase 2  Design        flow design_markdown_v1  OpenCode: Designer + Reviewer theo nhóm SC (B')
           Design theo system unit U-n (Files, Serves, Uses), endpoint branch, scenario path, DD-n
           -> review AC-ledger theo nhóm + global + consolidation -> tối đa 2 bản sửa -> design_trace_v1
           -> checkpoint Design
  Phase 3  Plan          plan_graph_v1            Harness dựng DAG + 1 lượt Planner (deepseek-flash)
           node = unit, cạnh có kiểu, SCC, base (hub), nhóm, lịch LPT cho k agent, test intent (unit/api/ui)
           -> gate G0-G7 -> checkpoint Plan
  Phase 4  Execution     hoc_execution_flow_v1    Codex CLI (vai làm gpt-6-luna max, vai review gpt-6-luna high)
           S0-S2 base trên worktree H -> reviewer-base -> checkpoint base
           S3    k agent, mỗi agent một worktree/branch -> merge queue FIFO sau gate typecheck + unit
           S4    integration: test e2e/api/ui + pipeline đầy đủ, lỗi sản phẩm gửi về chủ unit
           S5    reviewer-final đọc toàn bộ diff -> F-n gửi về chủ unit sửa hoặc bác bỏ (mỗi F-n có test đỏ trước, xanh sau)
           SQ    QA theo SC: nhóm <= 3 SC, mỗi nhóm một agent qa viết journey tests/qa/sc-<n>.qa.ts trên bản sao app
                 riêng (DB, API, web), tự kiểm bằng self_check.py -> Harness lấy bằng chứng trên DB gốc -> reviewer-qa
           S6    báo cáo + metrics -> checkpoint cuối (owner duyệt) -> hoc_execution_approved
```

Mode thực thi: `b` (mặc định) là k agent chạy song song theo kiểu CAID, `a` là một agent chạy cùng lịch đó tuần tự
(k = 1). Hai mode dùng chung base và nhóm việc của Plan, nên so sánh được với nhau.

Owner luôn là người duyệt checkpoint. Harness không bao giờ tự duyệt. Ranh giới bắt buộc: Harness chỉ chặn cứng những
gì máy quyết định được (schema, ID, phạm vi file, gate, đồ thị). Mọi phán đoán về nghĩa thuộc về reviewer, và reviewer
phải dẫn ID ổn định.

## Cấu trúc package

| Thư mục | Vai trò |
| --- | --- |
| `sdlc_harness/workflows/` | Graph trạng thái (`graph.py`), shell Phase 1-4 (`phase1.py`..`phase4*.py`). H-OC: `requirement_markdown_flow.py`, `design_markdown_flow.py`, `plan_graph_flow.py`, `hoc_execution.py` (owner actions, checkpoint), `hoc_execution_flow.py` (S0-S6), `hoc_e2e.py`, `hoc_execution_report.py` |
| `sdlc_harness/agents/` | `requirements/trace_v1.py`, `designer/design_trace_v1.py` + `prompts/`, `developer/plan_graph_v1.py`, `plan_planner_v1.py`, `hoc_packets.py`, `hoc_merge_queue.py`, `hoc_agent_state.py`. Phần còn lại của `agents/` là H-API |
| `sdlc_harness/llm/` | `opencode.py` (OpenCode worker), `codex.py` (Codex worker + luật lệnh G15), `step_review.py`, `client.py` (DeepSeek API, H-API), `fake.py` (fake LLM của H-API) |
| `sdlc_harness/repo_context/` | Sự thật về repo: `plan_facts.py` (package, barrel, test có sẵn, schema), `providers.py`, `landscape.py`, `codegraph.py` |
| `sdlc_harness/verification/` | Chạy các stage của profile (typecheck, unit, DB, build, e2e...) ngoài sandbox |
| `sdlc_harness/workspaces/` | Worktree theo run (`manager.py`), worktree theo agent và merge (`agent_worktrees.py`) |
| `sdlc_harness/profiles/` | Profile repo `typescript_fullstack_v1`: stage, lệnh, policy verification |
| `sdlc_harness/application/`, `interfaces/` | Command model dùng chung, CLI (`python -m sdlc_harness.cli`), HTTP API + Ops Dashboard |
| `sdlc_harness/storage/`, `events/`, `operations/` | `state.json`, artifact, event log, operation bền vững cho HTTP |
| `sdlc_harness/sources/`, `sync/` | Nạp use case (fixture `conduit`, `eTour`, Jira); sync Jira/Confluence/GitHub (H-OC hiện dùng `mock`) |

## Chạy một run H-OC

Cần: OpenCode v2 đã đăng nhập DeepSeek, Codex CLI đã đăng nhập, Docker Desktop (Postgres theo run), Node 24 và
Playwright Chromium, target repo đã chuẩn bị:

```bash
# một runtime root riêng cho mỗi run, có env.sh trỏ target repo + profile (xem .runtime/conduit-uc4-hoc-r4/env.sh)
source .runtime/<run-root>/env.sh
python -m sdlc_harness.cli prepare-target-repo --init-codegraph
```

| Bước | Lệnh |
| --- | --- |
| Phase 1 | `scripts/run_phase1_step_review.py --dataset conduit --use-case UC4 ...`. Trả lời câu hỏi bằng `--markdown-answers '{"Q-1": "a"}'` (bỏ trống thì lấy phương án đề xuất). Hiện chưa có lệnh CLI/HTTP cho bước trả lời |
| Mỗi checkpoint | `python -m sdlc_harness.cli approve-checkpoint --run-id <run> --checkpoint-id <id> --runtime-root "$SDLC_RUNTIME_ROOT_UC1"` |
| Chạy stage tiếp theo (Phase 4) | `python -m sdlc_harness.cli continue-run --run-id <run> --runtime-root ...` (mỗi lệnh chạy một stage: S3, S4, rồi S5 + SQ + S6) |
| QA lại / chạy tiếp | `rerun-qa --reason ... [--from-commit <sha trước SQ>]` (epoch SQ mới); `resume-execution --reason ...` (run `blocked` không do ngân sách) |
| Làm lại | `restart-design`, `restart-plan --reason`, `restart-execution --reason` (cất kết quả cũ vào `runs/<run>/audit/`) |
| Ngân sách | `adjust-budget --budget-id hoc_integration_repairs|hoc_qa_repairs --limit N --reason ...` |
| Đọc trạng thái | `get-status --run-id <run>`; artifact nằm ở `<runtime-root>/runs/<run>/` |

Khóa cấu hình chính (xem `.env.example`, `core/config.py`):

| Khóa | Mặc định | Ý nghĩa |
| --- | --- | --- |
| `SDLC_LLM_MODE` | `fake` | `deepseek` thì run mới đi H-OC. `fake` hiện vẫn đi đường H-API |
| `SDLC_PHASE1_OPENCODE_MODEL`, `SDLC_PHASE1_OPENCODE_REVIEWER_MODEL` | `deepseek/deepseek-flash#high`, `deepseek/deepseek-v4-pro#high` | Worker Phase 1-3 |
| `SDLC_HOC_PARALLEL_AGENTS` | `3` | Số agent k của Plan (Phase 3) |
| `SDLC_HOC_WORKER` | `codex` | Worker Phase 4 |
| `SDLC_HOC_CODEX_MODEL` / `_EFFORT` | `gpt-6-luna` / `max` | Vai làm (base, agent-i, integration) |
| `SDLC_HOC_CODEX_REVIEWER_MODEL` / `_EFFORT` | `gpt-6-luna` / `high` | Vai review (reviewer-base, reviewer-scope, reviewer-final) |
| `SDLC_HOC_EXECUTION_MODE` | `b` | `a` = một agent, `b` = song song |
| `SDLC_HOC_BASE_REVIEW_PAUSE` | bật | Dừng ở checkpoint base |
| `SDLC_PROJECT_PROFILE`, `SDLC_TARGET_REPO_PATH`, `SDLC_TARGET_REPO_REMOTE` | `typescript_fullstack_v1`, ... | Target repo |

Config Phase 4 được ghi cố định vào run lúc duyệt Plan. Đổi `.env` sau thời điểm đó không ảnh hưởng run đang chạy.

## Test

Chỉ chạy các test phủ phần vừa sửa. Bộ test đầy đủ mất khoảng 25 phút, riêng `tests/test_phase4.py` (H-API) đã mất
khoảng 21-24 phút.

```bash
python -m pytest tests/test_hoc_*.py tests/test_plan_graph_v1.py tests/test_plan_graph_flow.py \
  tests/test_plan_facts.py tests/test_design_trace_v1.py tests/test_design_markdown_flow.py \
  tests/test_requirement_markdown_flow.py tests/test_opencode_worker.py tests/test_import_contracts.py -q
```

Trước khi commit: `docs/maintenance/a-d-tools/clean_check.sh <tests>` (tài liệu local) chạy trong một worktree sạch.

## HTTP API và Niko

```bash
python -m sdlc_harness.interfaces.http          # API + Ops Dashboard tại http://127.0.0.1:7788/
curl http://127.0.0.1:7788/api/v1/health
```

Mọi lệnh ghi đều trả `202 Accepted` kèm URL operation để poll, và cần header `Idempotency-Key`. Khi đặt
`SDLC_API_TOKEN`, mọi endpoint ngoài health đều cần bearer token. Niko chỉ gọi HTTP API, không gọi CLI.

Lưu ý: hiện Niko mới biết các status của H-API (Phase 1-4 cũ). Các status của H-OC (`waiting_hoc_base_review`,
`hoc_executing`, `waiting_hoc_execution_review`, `hoc_execution_approved`) và các owner action mới chưa được đưa sang
Niko.

## Tài liệu

`docs/` là tài liệu local, không commit. Các file chính:

- Plan theo phase của H-OC: `docs/maintenance/2026-11-26-h-oc-phase1-markdown-first-plan.md`,
  `...-phase2-design-plan.md`, `2026-11-27-h-oc-phase3-plan-graph.md`, `2026-11-27-h-oc-phase4-execution-plan.md`,
  `2026-11-29-h-oc-qa-per-sc-plan.md` (QA theo SC, mục 11-16 = SQ song song).
- Bằng chứng và số đo: `docs/evaluation/UC4/H-OC-r4/` (step1-step5).
- Thiết kế đánh giá: `docs/evaluation/2026-11-25-four-arm-design-and-h-oc-notes.md`.
- Tài liệu H-API (lịch sử): `docs/phase-1/` .. `docs/phase-4/`, `docs/role-specific-agent-loop-upgrade/`,
  `docs/platform-api-dashboard/`.
