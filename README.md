# SDLC Harness

SDLC Harness là lớp **điều khiển workflow** trong đồ án Agent Harness hỗ trợ chuyển giao ngữ cảnh trong quy trình
phát triển phần mềm. Harness nhận một use case, rồi đưa nó qua các bước Requirement → Design → Plan → Code. Ở mỗi
bước, Harness giữ state, artifact, checkpoint của owner, và kiểm bằng máy mọi thứ quyết định được mà không cần hiểu
nghĩa câu chữ. Phần việc viết, thiết kế và code do Codex CLI làm (worker).

```text
Niko_Agent    = conversational control: Telegram, hiểu intent, đọc status, hỏi owner, báo kết quả
SDLC_Harness  = workflow execution: state, artifact, checkpoint, gate máy, worktree, merge queue, số đo
Worker        = Codex CLI ở mọi phase
Target repo   = repo sản phẩm mà run sửa, mỗi run có worktree riêng (hiện là SDLC_Target_Conduit)
```

## Kiến trúc SDLC Harness

[![Sơ đồ kiến trúc SDLC Harness với worker Codex CLI, các lớp điều phối, chỉ dẫn, giới hạn, công cụ, kiểm tra và kho trạng thái](assets/SDLC_Harness_Kien_Truc.png)](assets/SDLC_Harness_Kien_Truc.png)

## Một hệ: H-OC

Repo chỉ còn **H-OC**: Harness điều khiển, Codex CLI làm việc. Hệ cũ **H-API** (Harness tự chạy vòng tool-call qua
DeepSeek API) và worker OpenCode đã khai tử ngày 13-12-2026, code của chúng còn trong lịch sử git. Run H-API cũ chỉ còn
`get-status`, `python -m sdlc_sync sync-run --run-id R` và `cleanup-run-workspace`; lệnh khác trả `h_api_run_retired`.

## Luồng

```text
use case (fixture / Jira)
  Phase 1  Requirement   flow markdown_first_v3   Codex: Refiner + Reviewer
           Refiner viết requirements-draft.md (UC-n, AC-n, IMP-n, Q-n) -> Harness kiểm khung -> Reviewer
           -> owner trả lời câu hỏi MỘT lượt -> Refiner đưa câu trả lời vào -> review lại -> requirement_trace_v1
           -> checkpoint Requirement (owner duyệt)
  Phase 2  Design        flow design_markdown_v1  Codex: Designer + Reviewer theo nhóm SC (B')
           Design theo system unit U-n (Files, Serves, Uses), endpoint branch, scenario path, DD-n
           -> review theo nhóm + global, Designer chỉ nhận finding blocking -> tối đa 2 bản sửa -> design_trace_v1
           -> checkpoint Design
  Phase 3  Plan          plan_graph_v1            Harness dựng DAG + 1 lượt Planner (Codex)
           node = unit, cạnh có kiểu, SCC, base (hub), nhóm, lịch LPT cho k agent, test intent (unit/api/ui)
           -> gate G0-G7 -> checkpoint Plan (duyệt Plan = ghim config Phase 4, bắt đầu S0)
  Phase 4  Execution     hoc_execution_flow_v1    Codex CLI
           S0-S2 base trên worktree H -> reviewer-base -> checkpoint base
           S3    k agent, mỗi agent một worktree/branch -> merge queue FIFO sau gate typecheck + unit
           S4    integration: test e2e/api/ui + pipeline đầy đủ, lỗi sản phẩm gửi về chủ unit
           S5    reviewer-final đọc toàn bộ diff -> F-n gửi về chủ unit sửa hoặc bác bỏ (mỗi F-n có test đỏ trước, xanh sau)
           SQ    QA theo SC: nhóm <= 3 SC, song song theo RAM đo được, reviewer-qa chấm từng SC/AC
           SA    thay SQ khi run bật luồng nghiệm thu: chạy bộ test nghiệm thu đã khóa trên code mới
           SU    UX (chỉ mode b, tắt mặc định): evidence + axe -> reviewer-ux -> agent ux sửa web -> kiểm lại
           S6    báo cáo + metrics -> checkpoint cuối (owner duyệt) -> hoc_execution_approved
```

Mode thực thi: `b` (mặc định) là k agent chạy song song theo kiểu CAID, `a` là một agent chạy cùng lịch đó tuần tự
(k = 1). Hai mode dùng chung base và nhóm việc của Plan, nên so sánh được với nhau.

Owner luôn là người duyệt checkpoint. Harness không bao giờ tự duyệt. Ranh giới bắt buộc: Harness chỉ chặn cứng những
gì máy quyết định được (schema, ID, phạm vi file, gate, đồ thị). Mọi phán đoán về nghĩa thuộc về reviewer, và reviewer
phải dẫn ID ổn định.

## Luồng nghiệm thu (tùy chọn, tắt mặc định)

Bật bằng `SDLC_ACCEPTANCE_LANE=1` trước khi duyệt Requirement. Luồng này viết một bộ test nghiệm thu độc lập với người
code: người viết test không đọc code, và bộ test bị khóa trước khi Phase 4 bắt đầu. Luồng chạy thành tiến trình riêng,
trong repo riêng của run (`runs/<run>/acceptance/`), song song với luồng chính. Ba vai Codex: `acceptance` (viết check,
test), `acceptance-adapter` (viết adapter), `acceptance-reviewer` (chấm).

```text
duyệt Requirement
  |-- luồng chính: Phase 2 Design -> Phase 3 Plan -> Phase 4 ...
  |
  '-- luồng nghiệm thu (song song)
       Bước 0  Check     từ AC đã duyệt viết các check AC-n.k (checks.md); điểm mơ hồ thì tự quyết và ghi Q-n
                         (addendum.md) -> reviewer -> tối đa 2 bản sửa (bản 2 chỉ kiểm máy) -> commit
       Bước 1  Test mù   Harness dựng baseline-facts.json từ commit gốc (migration + seed trên DB tạm, danh sách
                         route) -> agent viết test cho từng check, không đọc code, gọi hành động qua adapter.d.ts
                         -> typecheck + self-check -> reviewer -> tối đa 2 bản sửa -> commit
       Bước 2  Adapter   chờ Design được duyệt (waiting_design) -> adapter API/data đọc code cũ, thử bằng
                         adapter_probe.py / adapter_action.py -> reviewer
               Đối chứng chạy bộ test trên code cũ: check phải đỏ đúng lý do. Lỗi thực thi quay về adapter hoặc
                         người viết test (repair_check.py chạy lại check); check chỉ kẹt vì code cũ thiếu điều kiện
                         được ghi blocked_on_baseline sau khi Harness đối chiếu bằng chứng
               Khóa      ghim hash test + adapter -> commit -> waiting_sa

Phase 4 (luồng chính)
  S0     như luồng chính, rồi chờ luồng nghiệm thu khóa xong bộ test (nếu chưa xong)
  S1-S5  như luồng chính
  SA     (thay SQ) agent viết adapter web thao tác qua UI thật (browserPage) -> chạy bộ test đã khóa trên H
         -> còn check đỏ, hoặc reviewer chấm bằng chứng thấy chưa đạt -> reviewer phân loại từng check:
            adapter (sửa adapter) | test (bỏ assertion vượt check, reviewer chấm lại)
            | product (gửi chủ unit sửa qua merge queue + gate)
            | ambiguous (văn bản đã duyệt không rõ) -> chạy lại, trong ngân sách hoc_qa_repairs
         -> đạt hết: ghi acceptance_head
  SU     mode b bật mặc định khi run dùng SA
  S6     báo cáo -> checkpoint cuối
```

Lệnh riêng: `acceptance-lane --resume --reason ...` (luồng `blocked`), `acceptance-lane --restart-step N --reason ...`
(làm lại từ bước N, cất bản cũ vào audit), `acceptance-lane --restart-baseline --reason ...` (chạy lại đối chứng từ
adapter và test đã kiểm). `rerun-qa` mở một epoch SA mới. Tiến độ luồng hiện trong `get-status` (mục
`acceptance_lane`).

## Cấu trúc package

```text
SDLC_Harness/
├── sdlc_harness/                engine: state, phase, gate, điều khiển agent
│   ├── core/                    lỗi, cấu hình, run_state, chạy lệnh con có giới hạn (process.py)
│   ├── profiles/                profile repo đích (typescript_fullstack_v1), manifest, snapshot ghim vào run
│   ├── storage/                 state.json, artifact, khóa (locks.py)
│   ├── events/                  event log của run (events.jsonl)
│   ├── sources/                 nạp use case từ fixture conduit, eTour hoặc issue Jira
│   ├── verification/            chạy stage typecheck, unit, DB, build, e2e ngoài sandbox
│   │   ├── registry.py          danh mục lệnh đã duyệt
│   │   ├── policy.py            stage nào chạy, theo profile đã ghim
│   │   └── seed_spec.py         chạy spec Playwright cần dữ liệu riêng
│   ├── workspaces/              worktree theo run và theo agent, đọc pull request khi dọn workspace
│   ├── repo_context/            đọc code repo đích (TypeScript/npm): package, barrel, test có sẵn, route
│   ├── workers/                 Codex worker, G15 (command_rules.py), ghim worker Phase 1–3
│   ├── agents/                  giao việc và đọc câu trả lời của từng vai, chia theo phase
│   │   ├── requirement/         trace, công cụ đọc nguồn, prompt Refiner/Reviewer
│   │   ├── design/              trace, tự kiểm, prompt Designer/Reviewer
│   │   ├── plan/                task_graph.py (DAG task, lịch LPT), planner.py, prompt Planner
│   │   └── execution/           turn, scope, review, findings, answers, qa, ux
│   ├── workflows/               trạng thái và vòng gọi agent, chia theo phase (bản đồ ở __init__.py)
│   │   ├── graph.py             trạng thái và lệnh hợp lệ
│   │   ├── run_intake.py        tạo run, get-status
│   │   ├── retirement.py        lệnh còn cho run cũ
│   │   ├── requirement/         workflow.py (lệnh owner, checkpoint) + flow.py (vòng gọi agent)
│   │   ├── design/              như trên
│   │   ├── plan/                như trên
│   │   ├── execution/           Phase 4, flow.py ghép các stage:
│   │   │   ├── base.py          S0–S2
│   │   │   ├── wave.py          S3: k agent, merge queue
│   │   │   ├── integration.py   S4
│   │   │   ├── final_review.py  S5
│   │   │   ├── qa/              SQ
│   │   │   ├── ux/              SU
│   │   │   ├── checkpoint.py    S6
│   │   │   ├── engine/          máy dùng chung: journal, gọi agent, gate, khóa test, e2e, merge queue
│   │   │   └── agent_tools/     công cụ Harness đưa cho agent
│   │   ├── acceptance/          luồng nghiệm thu (SA)
│   │   └── assets/              script .ts.txt, .cjs chép vào H
│   ├── application/             command, settings, dispatch dùng chung cho CLI và HTTP
│   └── cli.py                   python -m sdlc_harness.cli
├── sdlc_sync/                   đồng bộ checkpoint lên Jira/Confluence (python -m sdlc_sync)
├── sdlc_server/                 dịch vụ HTTP, dùng sdlc_harness
│   ├── http.py                  API /api/v1 cho Niko (python -m sdlc_server)
│   ├── operations/              hàng đợi operation bền vững
│   └── dashboard/               trang ops cho run H-OC tại / và /ops
├── tests/                       test theo package và phase: core/, …, execution/, server/, sync/
└── fixtures/                    nội dung use case (conduit/, etour/)
```

Phụ thuộc một chiều: `sdlc_server` → `sdlc_sync` → `sdlc_harness`; engine không import hai package kia (`tests/test_import_contracts.py` kiểm luật tầng). `sdlc_sync` chỉ hiểu artifact của run H-API cũ; đặt `SDLC_SYNC_ENABLED=0` để tắt cả CLI và action HTTP `sync_run`.

## Cài đặt

Cần Python 3.10 trở lên. Harness chạy từ gốc repo (`python -m sdlc_harness.cli`, `python -m sdlc_server`), không cần
cài thành package. Ngoài thư viện chuẩn, chỉ cần:

```bash
python -m pip install "pytest>=7.4,<9" "pytest-xdist>=3.6,<4"   # chạy test
python -m pip install "Pillow>=10"                             # SQ ghi nhãn bước lên ảnh bằng chứng; thiếu thì ảnh không có nhãn
```

Các phiên bản này khai báo trong `pyproject.toml` (nhóm `test` và `qa`). File đó cũng chứa cấu hình pytest (thư mục
`tests`, marker `integration` và `journey`), nên `python -m pytest` chạy được mà không cần thêm tham số.

## Chạy một run

Cần: Codex CLI đã đăng nhập, Docker Desktop (Postgres theo run), Node 24 và Playwright Chromium, target repo có sẵn ở
`SDLC_TARGET_REPO_PATH`. Mỗi run dùng một runtime root riêng có `env.sh` trỏ target repo, profile và model:

```bash
source .runtime/<run-root>/env.sh
python -m sdlc_harness.cli start-or-get-run --dataset conduit --use-case UC4 --requested-by owner \
  --sync-mode mock --runtime-root "$SDLC_RUNTIME_ROOT_UC1"
```

Mọi lệnh dưới đây nhận `--run-id <run> --runtime-root "$SDLC_RUNTIME_ROOT_UC1"`:

| Bước | Lệnh |
| --- | --- |
| Trả lời câu hỏi Phase 1 | `answer-markdown-questions --answered-by owner --answer Q-1=... [--answer Q-2=...]` (câu bỏ trống lấy phương án đề xuất) |
| Mỗi checkpoint | `approve-checkpoint --checkpoint-id <id>` |
| Chạy tiếp | `continue-run` (mỗi lệnh chạy một công đoạn, cũng là lối tiếp tục của run đang dở) |
| QA lại | `rerun-qa --reason ... [--from-commit <sha trước SQ>]` (epoch SQ/SA mới); `rerun-qa-review --reason ...`; `rerun-ux --reason ... [--from-commit <sha>]` |
| Chạy tiếp sau khi dừng | `resume-execution --reason ...` (run `blocked` không do ngân sách); `acceptance-lane --resume` cho luồng nghiệm thu |
| Làm lại | `restart-plan --reason ...`, `restart-execution --reason ...` (cất kết quả cũ vào `runs/<run>/audit/`) |
| Ngân sách | `adjust-budget --budget-id hoc_integration_repairs\|hoc_qa_repairs\|hoc_ux_repairs --limit N --reason ...` |
| Đọc trạng thái | `get-status`; artifact nằm ở `<runtime-root>/runs/<run>/` |

H-OC chưa có `restart-design`.

Khóa cấu hình chính (xem `.env.example`, `core/config_schema.py`):

| Khóa | Mặc định | Ý nghĩa |
| --- | --- | --- |
| `SDLC_PHASE_WORKER`, `SDLC_HOC_WORKER` | `codex` | Worker Phase 1-3 và Phase 4 (chỉ nhận `codex`) |
| `SDLC_PHASE_CODEX_MODEL` / `_EFFORT` | `gpt-6-luna` / `max` | Vai viết Requirement, Design, Plan |
| `SDLC_PHASE_CODEX_REVIEWER_MODEL` / `_EFFORT` | `gpt-6-sol` / `high` | Vai review Requirement, Design |
| `SDLC_HOC_CODEX_MODEL` / `_EFFORT` | `gpt-6-luna` / `max` | Vai làm Phase 4 (base, agent-i, integration, qa) |
| `SDLC_HOC_CODEX_REVIEWER_MODEL` / `_EFFORT` | `gpt-6-sol` / `high` | Vai review Phase 4 (reviewer-base, reviewer-scope, reviewer-final) |
| `SDLC_ACCEPTANCE_LANE`, `SDLC_ACCEPTANCE_CODEX_*`, `SDLC_ACCEPTANCE_REVIEWER_*` | tắt, model như trên | Luồng nghiệm thu |
| `SDLC_HOC_PARALLEL_AGENTS` | `3` | Số agent k của Plan (Phase 3) |
| `SDLC_HOC_EXECUTION_MODE` | `b` | `a` = một agent, `b` = song song |
| `SDLC_HOC_BASE_REVIEW_PAUSE` | bật | Dừng ở checkpoint base |
| `SDLC_HOC_QA_ENABLED`, `SDLC_HOC_UX_ENABLED`, `SDLC_HOC_TEST_FIRST` | bật, tắt, bật | SQ, SU, viết unit test trước code |
| `SDLC_PROJECT_PROFILE`, `SDLC_TARGET_REPO_PATH`, `SDLC_TARGET_REPO_REMOTE` | `typescript_fullstack_v1`, ... | Target repo |

Worker và model Phase 1-3 được ghim vào run lúc tạo run; config Phase 4 được ghim lúc duyệt Plan. Đổi `.env` sau thời
điểm đó không ảnh hưởng run đang chạy.

## Test

Chỉ chạy các test phủ phần vừa sửa. Bộ test đầy đủ khoảng 1.380 test, mất khoảng 50 phút.

```bash
python -m pytest tests/execution tests/workflows/test_fake_chain.py tests/plan/test_task_graph.py \
  tests/plan/test_flow.py tests/repo_context/test_plan_facts.py tests/design \
  tests/requirement/test_flow.py tests/workers/test_codex.py tests/test_import_contracts.py -q
```

`tests/workflows/test_fake_chain.py` chạy một run H-OC giả qua các lệnh công khai tới `hoc_execution_approved`;
ở gốc `tests/`, `test_import_contracts.py` báo lỗi nếu lối vào H-OC nạp lại module đã khai tử.

Trước khi commit: `docs/maintenance/a-d-tools/clean_check.sh <tests>` (tài liệu local) chạy trong một worktree sạch.

## HTTP API và Niko

```bash
python -m sdlc_server                          # API tại http://127.0.0.1:7788/api/v1
curl http://127.0.0.1:7788/api/v1/health
```

Lệnh tạo run và action trên run trả `202 Accepted` kèm URL operation để poll, và cần header `Idempotency-Key`. Khi
đặt `SDLC_API_TOKEN`, mọi endpoint ngoài health đều cần bearer token. Niko chỉ gọi HTTP API, không gọi CLI.

Lưu ý: Niko hiện chỉ biết status và action của H-API cũ; trên run mới, các action riêng của H-API bị từ chối. Status H-OC
(`hoc_executing`, `waiting_hoc_base_review`, `waiting_hoc_execution_review`, `hoc_execution_approved`) và các owner
action H-OC chưa được đưa sang Niko. Trang ops có ở cả `/` và `/ops`.

### Trang ops

Trang ops cho run H-OC ở `http://127.0.0.1:7788/ops`:

| Trang | Dùng để |
| --- | --- |
| Lần chạy | Trang đầu: giới thiệu bốn giai đoạn và các run đang chạy hoặc chờ chủ dự án. Chọn use case trong `fixtures/conduit`, xem trước nội dung rồi tạo run mới; use case đang có run chưa kết thúc thì nút dẫn tới run đó (vào runtime root của server); danh sách run của các runtime root đang xem. Mỗi run có tab: Tổng quan (việc đang diễn ra, bốn giai đoạn, diễn biến), Việc cần làm, Yêu cầu, Thiết kế, Kế hoạch, Thực thi (từng stage S0–S6, SQ, SA, SU), Chi phí theo model. Nhóm Kỹ thuật có Lượt agent (kèm prompt đã gửi), Nhật ký, Tài liệu (Markdown, so hai phiên bản, dấu khóa checkpoint), Tệp, Phiên bản (bản kê), Điểm đánh giá |
| Đánh giá | Bảng điểm của các run cùng use case (tiêu chí chưa có số liệu ghi rõ lý do); so 2–6 run có bản kê và chỉ ra yếu tố khác nhau |
| Prompt | Prompt Phase 1–3, xếp theo thứ tự chạy (prompt Phase 4 được ghép riêng cho từng lượt nên không sửa ở đây): lưu bản sửa (mỗi lần lưu là một phiên bản), chọn bản dùng cho run mới, so với bản mặc định, xuất ra file trong repo |
| Cấu hình | Tóm tắt mô hình và cách chạy; xem và sửa cấu hình runtime theo phase; so giá trị một run đã ghim với cấu hình hiện tại |

Phase 1 của run tạo từ trang chạy ngay trong server: đừng tắt server trước khi run dừng ở câu hỏi hoặc điểm duyệt. Các
thao tác sau đó chạy thành tiến trình riêng.

Tab **Việc cần làm** hiển thị các thao tác run đang cho phép. Có thể trả lời câu hỏi Phase 1, gõ "duyệt" hoặc "approve"
để duyệt checkpoint, chạy công đoạn kế tiếp bằng **Chạy tiếp**, hoặc chọn commit và ghi lý do để chạy lại QA/UX.
Bảng thao tác hiển thị trạng thái, PID và liên kết tới log của từng tiến trình.

- Chỉ run thuộc runtime root của server mới thao tác được; run ở root khác chỉ xem. Cách bật server cho một root ở
  dưới.
- Action dài chạy thành tiến trình riêng. Tắt server thì run vẫn chạy. Khi bật lại, server tiếp tục theo dõi.
  Log nằm ở `runs/<id>/ops_processes/<op>/output.log`.
- **Dừng sau lượt này** cho lượt Codex đang chạy làm xong và dừng trước lượt kế tiếp. Dùng được cả với run chạy bằng CLI.
  Luồng nghiệm thu (`acceptance-lane`) bỏ qua yêu cầu này: dừng nó bằng **Dừng ngay** rồi chạy lại với `--resume`.
- **Dừng ngay** kết thúc cả cây tiến trình do trang mở. Tiếp tục bằng **Chạy tiếp**, hoặc chạy lại SQ/SU bằng
  **Chạy lại kiểm thử**/**Chạy lại phần giao diện**. Thao tác `acceptance-lane` vẫn dùng CLI hoặc API.
- **Đóng lần chạy** ở đầu trang của run giữ nguyên dữ liệu và cho use case đó tạo run mới. **Mở lại lần chạy** đưa run về
  đúng chỗ đã dừng, khi không có run nào khác của cùng use case đang mở. CLI: `cancel-run`, `reopen-run`.

Trang Cấu hình ghi file cấu hình runtime. Trang Prompt ghi kho prompt và có thể xuất bản sửa vào file prompt mặc định
trong repo (tự xem diff rồi commit).

**Bật server để xem run.** Từ thư mục repo, trong Git Bash:

```bash
export SDLC_API_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(24))')"
echo "$SDLC_API_TOKEN"                         # chép chuỗi này
SDLC_OPS_RUNTIME_ROOTS=".runtime/conduit-uc4-hoc-r6-retry2;.runtime/conduit-uc4-o3b-r1" \
  python -m sdlc_server --port 7788
```

Hoặc trong PowerShell (biến `$env:` giữ tới khi đóng cửa sổ, nên lần sau trong cùng cửa sổ chỉ cần dòng cuối):

```powershell
$env:SDLC_API_TOKEN = python -c "import secrets; print(secrets.token_urlsafe(24))"
$env:SDLC_API_TOKEN                            # chép chuỗi này
$env:SDLC_OPS_RUNTIME_ROOTS = ".runtime/conduit-uc4-hoc-r6-retry2;.runtime/conduit-uc4-o3b-r1"
python -m sdlc_server --port 7788
```

1. Mở `http://127.0.0.1:7788/ops`, bấm nút **Token**, dán chuỗi vừa chép. Token chỉ giữ trong tab trình duyệt.
2. Trang run tự làm mới: 5 giây một lần khi run đang chạy, 30 giây khi run rảnh. Trang Đánh giá, Prompt, Cấu hình không
   tự làm mới (để không mất chữ đang gõ). Nút **Làm mới** tải lại ngay.
3. Dừng server: `Ctrl+C` trong cửa sổ đang chạy server.

- `SDLC_OPS_RUNTIME_ROOTS`: các runtime root muốn xem, cách nhau bằng `;` (nhớ để trong dấu nháy), tính từ thư mục repo
  hoặc đường dẫn tuyệt đối. Bỏ trống thì trang chỉ xem runtime root của server. Đổi danh sách thì bật lại server.
- Cổng 7788 đang bận thì đổi `--port`.
- Không đặt `SDLC_API_TOKEN` thì API không đòi token: chỉ nên vậy khi server nghe ở `127.0.0.1` (mặc định).

**Bật server để thao tác trên run, sửa cấu hình và prompt của một runtime root.** Runtime root của server (`--runtime-root`, mặc định
`.runtime`) quyết định trang ghi vào đâu:

- trang Cấu hình ghi vào `<runtime root>/config.json` (trừ khi đặt `SDLC_RUNTIME_CONFIG_FILE`);
- trang Prompt lưu bản sửa ở `<thư mục chứa file cấu hình>/prompts/`.

Run tạo bằng CLI với cùng `--runtime-root` đọc đúng file cấu hình và kho prompt đó. Ví dụ làm việc với root của một run
(phải dùng Git Bash, vì `env.sh` là script bash):

```bash
source .runtime/conduit-uc4-o3b-r1/env.sh       # cấu hình của root đó (repo đích, model...)
export SDLC_API_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(24))')"; echo "$SDLC_API_TOKEN"
SDLC_OPS_RUNTIME_ROOTS="$SDLC_RUNTIME_ROOT_UC1;.runtime/conduit-uc4-hoc-r6-retry2" \
  python -m sdlc_server --runtime-root "$SDLC_RUNTIME_ROOT_UC1" --port 7788
```

- Thứ tự ưu tiên cấu hình, nguồn sau đè nguồn trước: mặc định trong code → `.env` → `config.json` của runtime → biến
  môi trường → tham số lệnh (ví dụ `--sync-mode`).
- Vì vậy sau khi `source env.sh`, các khóa có trong `env.sh` bị khóa trên trang Cấu hình (biến môi trường đè
  `config.json`). Muốn đổi khóa đó thì sửa `env.sh` rồi bật lại server.
- Trường cần khởi động lại (có dấu trên trang) chỉ có hiệu lực sau khi bật lại server.

## Tài liệu

`docs/` là tài liệu local, không commit. Các file chính:

- Plan theo phase của H-OC: `docs/maintenance/2026-11-26-h-oc-phase1-markdown-first-plan.md`,
  `...-phase2-design-plan.md`, `2026-11-27-h-oc-phase3-plan-graph.md`, `2026-11-27-h-oc-phase4-execution-plan.md`,
  `2026-11-29-h-oc-qa-per-sc-plan.md`, `2026-11-29-h-oc-ux-stage-plan.md`, `2026-12-03-h-oc-test-first-plan.md`.
- Khai tử H-API và OpenCode: `docs/maintenance/2026-12-01-h-api-retirement-execution-plan.md`.
- Bằng chứng và số đo: `docs/evaluation/UC4/` (`H-OC-r4/` … `H-OC-r6/`), báo cáo so sánh ba bên
  `docs/evaluation/UC4-arms-comparison.md`.
- Tài liệu đã khai tử (lịch sử): `docs/archive/h-api/` (Phase 1-4, platform API/dashboard, role-specific agent loop
  của H-API), `docs/archive/opencode/` (tool điều khiển OpenCode).
