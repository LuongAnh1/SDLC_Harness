# SDLC Harness Working Context

Khi làm việc trong repo này, nói tiếng Việt với chủ dự án, tự xưng là "em" và gọi người dùng là "anh". Giải thích bằng
tiếng Việt đơn giản.

Đọc mục "Việc đang làm" trước. Bản đầy đủ của file này trước khi viết gọn ngày 13-12-2026 (diễn biến N6, r4, r5, báo
cáo UC4, các quyết định cũ) ở `docs/archive/AGENTS-harness-2026-12-13.md`; bằng chứng và số đo ở `docs/`. Sau mỗi
phiên làm việc, cập nhật mục "Việc đang làm" của file này, và mục "Session Handoff: SDLC_Harness" của
`../Niko_Agent/AGENTS.md` khi trạng thái chung đổi.

## Repo này là gì

- **SDLC_Harness** là workflow execution harness của đồ án: giữ state, artifact, checkpoint, journal và điều khiển agent
  đi từ use case tới code đã kiểm. **Niko_Agent** là lớp hội thoại (Telegram), chỉ gọi Harness và đọc JSON trạng thái;
  việc đưa trạng thái H-OC sang Niko đang hoãn.
- **Chỉ còn H-OC:** Harness điều khiển Codex CLI ở mọi phase. **H-API** (Harness tự chạy vòng tool-call qua DeepSeek
  API) và OpenCode đã khai tử trên nhánh `feature/h-api-retirement` (13-12-2026); code cũ còn trong lịch sử git.
- Target thật: `../SDLC_Target_Conduit` (Conduit: Express 5 + Prisma 7 + Postgres, React 19 + Vite). Run dùng worktree
  riêng `../SDLC_Target_Conduit-worktrees/<run_id>` (gọi là H).

```text
UC text
 -> Phase 1 Requirement (markdown_first_v3): draft -> frame check -> review -> owner trả lời câu chặn một lượt
    -> answered review -> requirement_trace_v1 -> checkpoint
 -> Phase 2 Design (design_markdown_v1): unit U-n (Files, Serves, Uses), DD-n -> review B' song song, Designer chỉ
    nhận finding blocking -> <= 2 revise -> checkpoint
 -> Phase 3 Plan: DAG task từ Design + repo facts -> base task, nhóm, LPT trên k agent -> một lượt Planner -> checkpoint
    (duyệt Plan = ghim config Phase 4, bắt đầu S0)
 -> Phase 4 H-OC (Codex): S0-S2 base + checkpoint base -> S3 k agent, merge queue sau gate typecheck/unit (mode B;
    mode A: k = 1) -> S4 tích hợp + pipeline -> S5 reviewer-final, mỗi finding có test đỏ rồi xanh
    -> SQ QA theo SC (nhóm <= 3 SC, song song theo RAM đo được, reviewer-qa chấm từng SC/AC)
       hoặc SA nếu run bật luồng nghiệm thu (bộ test nghiệm thu viết mù song song Design, khóa trước Phase 4)
    -> SU UX (chỉ mode B, tắt mặc định): U0 evidence + axe -> U1 reviewer-ux -> U2 agent ux sửa web
       -> U3 journeys + pipeline -> U4 recheck -> ux_evidence_v1.html
    -> S6 báo cáo -> checkpoint cuối -> hoc_execution_approved
```

## Việc đang làm (cập nhật 14-12-2026)

**Tổ chức lại mã nguồn (13–14-12, nhánh `refactor/agents-by-phase`, tách từ `57a70b5`, đã push tới `f4403d6` ngày 14-12, PR #9 vào `main`, chưa merge).** Chia `agents/` và
`workflows/` theo phase, chú thích đầu file bằng tiếng Việt kèm sơ đồ luồng (kiểu waku-agent), Codex làm theo brief
`docs/maintenance/codex-tools/task-agents-reorg.md`, `task-workflows-reorg.md`, `task-execution-flow-split.md` với
skill ponytail.

- `e2ef04f`: `agents/` → `requirement/`, `design/`, `plan/`, `execution/`. Bộ đầy đủ 1.320 qua, 5 bỏ qua, 1 hỏng chập
  chờn (ca 401 `test_write_api.py`); `clean_check.sh` xanh.
- `c59c47c`: bước 1 `workflows/` → `requirement|design|plan|execution/{workflow,flow}.py`, `execution/qa|ux/`,
  `acceptance/`, `assets/`; xóa lệnh `adopt-run-workspace` (chỉ phục vụ run H-API cũ). Không đổi chuỗi lưu trong
  state/artifact/journal; launcher trong `audit/` của run cũ giữ đường dẫn module cũ (không chạy lại), mọi launcher
  đang dùng được sinh lại trước khi chạy, nên N6 chạy tiếp được. Bộ đầy đủ 1.314 qua, 5 bỏ qua, 1 hỏng chập chờn
  (`test_hoc_qa.py` WinError 10053, chạy lại qua).
- `f4403d6`: bước 2 và 2b (14-12; brief `task-execution-flow-split.md`, `task-execution-folders.md`):
  `execution/flow.py` từ 4.444 còn 279 dòng; `_Execution` ghép 10 mixin, mỗi stage một file (`base.py` S0–S2,
  `wave.py` S3, `integration.py` S4, `final_review.py` S5, `qa/stage.py` SQ, `ux/stage.py` SU, `checkpoint.py` S6).
  Máy dùng chung vào `engine/` (`shared.py` kiểu và hằng, `journal.py` journal và lệnh owner trên journal, `turns.py`
  gọi agent và gate, `locked_tests.py` test-first và khóa test, `e2e.py`); công cụ đưa cho agent vào `agent_tools/`
  (`turn_selfcheck.py`, `finding_edits.py`, `seed_tool.py`, `seed_spec.py`); `resources.py` vào `qa/`. Chỉ chuyển
  code: `docs/maintenance/codex-tools/check_execution_moves.py` so AST mọi hàm/hằng/method trong `execution/` với HEAD
  (402 định nghĩa; chỉ `agent_tools/turn_selfcheck.py:stage` đổi `parents[3]`→`[4]` và đường dẫn module trong
  launcher `turn_check.py`, sinh lại mỗi lượt). Test patch tên module phải patch ở mọi module đọc tên đó (ví dụ
  `_FIX_BUDGET` ở `engine.journal`, `wave`, `qa.stage`, `ux.stage`).
- Plan `docs/maintenance/2026-12-14-package-layout-plan.md` cho phần còn lại của `sdlc_harness/` (B3 xóa code chết
  sau khai tử, B4 sửa phụ thuộc ngược tầng, B5 chuyển/đổi tên, B6 chú thích, B7 tách lớp server). Trang ops về sau
  vẫn cần (viết lại cho H-OC ở R3.5), không xóa `ops/`, `operations/`. B7 (owner đồng ý 14-12): `interfaces/http.py`,
  `operations/`, `ops/` thành package `sdlc_server/` cùng repo (`python -m sdlc_server`), có test kiểm luật phụ thuộc
  một chiều; `storage`, `events`, `core`, `application`, CLI ở lại engine. Làm sau B5, cùng R3.5.
- `ad9af11` B3 (14-12, brief `task-b3-dead-code.md`): xóa nhánh đồng bộ Code Review trong `sync/` (giữ
  `GitHubPullRequestReader` cho dọn workspace), hàm/hằng lẻ không ai gọi, sửa docstring sai; khoảng 2.080 dòng. Giữ
  `storage/requirement_session.py` và nhánh `code_review_ready` trong `run_intake.py` vì `get-status` của run H-API cũ
  còn đọc (brief giả định sai; Codex so 36 phản hồi JSON trước/sau, giống hệt). 4 test transport chuyển từ checkpoint
  Code Review sang Design trong `test_phase2.py`. Bỏ `SDLC_LLM_TIMEOUT_SECONDS` (không bao giờ được dùng) và viết lại
  `.env.example` theo H-OC: chú thích từng khóa, ghi thời điểm ghim; không đưa `SDLC_SYNC_MODE` vào (lệnh luôn ghi đè
  bằng `--sync-mode`), `SDLC_HOC_UX_ENABLED` để dạng chú thích (đặt trống cũng tắt SU tự bật). Bộ đầy đủ 1.310 qua,
  5 bỏ qua, 0 hỏng.
- B4 (14-12, brief `task-b4-layer-deps.md`; commit trước bộ đầy đủ, bộ đầy đủ chạy chung sau B5): `core/process.py` (`run_bounded`, `kill_process_tree` từ
  `verification/runner.py`), `run_scoped_env` công khai, `seed_spec.py` về `verification/`, `WorkspaceFileLock` thành
  lớp con của `RuntimeActionLock` trong `storage/locks.py`, `make_merge_gate` (cùng `_GATE_LOCK`) sang
  `workflows/execution/engine/merge_gate.py`, `core/__init__.py` bỏ nạp trễ. Kiểm: `check_execution_moves.py --root
  sdlc_harness --rename _run_bounded=run_bounded --rename _kill_process_tree=kill_process_tree --rename
  _run_scoped_env=run_scoped_env` chỉ báo 5 chỗ được phép.
- B5 (14-12, brief `task-b5-moves-renames.md`): `llm/` → `workers/` (`phase_worker.py` → `phase.py`, `g15.py` →
  `command_rules.py`, `types.py` + `json_utils.py` → `answers.py`), `profiles/verification.py` →
  `verification/policy.py`, `profiles/retirement.py` → `workflows/retirement.py`, `profiles/planning.py` gộp vào
  `registry.py`, `storage/requirement_{gaps,session}.py` → `workflows/requirement/{gaps,legacy_session}.py`,
  `repo_context/runtime_config.py` → `manifests.py` (`_workspaces` → `package_workspaces`), bỏ BOM 11 file, docstring
  tiếng Việt cho file chuyển. Script AST chỉ báo `__all__` của `profiles` và khối `TYPE_CHECKING` (đổi tên file).

**Khai tử H-API và OpenCode: xong R1–R4.** R4 đã commit (`57a70b5` Harness, `54a693c` Niko); Harness đã push 14-12, Niko chưa push.

- Nhánh `feature/h-api-retirement`: R1–R3 (tới `0a72f86`) đã merge vào `main` qua PR #7; R4 `57a70b5` (chỉ tài liệu) ở PR #8, chưa merge. Nhánh tách từ
  `feature/l5.1.8-plan-entity-units` (origin ở `0c9bcb4`) nên chứa thêm `a0026ea`, `6bf8843`, `c4c64ee`.
  R1.1–R1.6, R2, R3.1–R3.4 là 11 commit `f5d483c` → `0a72f86`. Quyết định của anh ghi ở đầu
  `docs/maintenance/2026-12-01-h-api-retirement-execution-plan.md`; brief giao Codex ở `docs/maintenance/codex-tools/task-r*.md`.
- R4 (13-12): viết lại `README.md`, file này và handoff của Niko; chuyển `docs/phase-1` … `docs/phase-4`,
  `docs/platform-api-dashboard/`, `docs/role-specific-agent-loop-upgrade/` vào `docs/archive/h-api/`, tool OpenCode
  `docs/evaluation/tools/oc_*` vào `docs/archive/opencode/tools/`.
- Hiện trạng code:
  - `SDLC_PHASE_WORKER` và `SDLC_HOC_WORKER` chỉ nhận `codex` (mặc định). Đã xóa H-API (`phase1–4`, `phase4_*`,
    `approval.py`, agent H-API, `llm/client.py`, `llm/fake.py`), OpenCode (`llm/opencode.py`), Code Review và
    publication của Phase 4, cờ `--llm-mode`, khóa `SDLC_LLM_MODE`/`_API_KEY`/`_MODEL`, lệnh `prepare-target-repo`.
    Giữ `sync/`. `SDLC_LLM_TIMEOUT_SECONDS` bỏ ở B3 (Phase 1 chỉ dùng hai khóa timeout riêng).
  - Run H-API cũ (state không có `requirement_opencode_flow`) chỉ còn `get-status`, `sync-run`, `cleanup-run-workspace`;
    lệnh khác trả `h_api_run_retired`. Run ghim OpenCode trả `phase_worker_pin_invalid` (Phase 1–3) hoặc
    `hoc_worker_unavailable` (Phase 4). N6 và `uc4-design-blocking-r2` ghim Codex nên vẫn chạy tiếp được.
  - Không đổi tên trường state có chữ "opencode" (run cũ dùng để nhận biết H-OC). `config.json` của runtime còn khóa
    đã bỏ thì bỏ qua (danh sách `_RETIRED_KEYS` trong `core/runtime_config.py`); `.env`/`env.sh` cũ có khóa thừa vẫn nạp.
- Kiểm tra: bộ đầy đủ trên `0a72f86`, worktree sạch, ngoài sandbox: 1.315 qua, 11 bỏ qua, 0 hỏng (23 phút 30 giây).
  Anh chốt 13-12 không cần run thật sau khai tử.

**Báo cáo UC4 (A1, A2, H-OC).** Chờ anh xem bộ slide và góp ý.

- Điểm trên 29 AC: A1 24, A2 28, H-OC sau S5 (`070694b`) 29. Báo cáo chi tiết `docs/evaluation/UC4-arms-comparison.md`
  (mục 6.2 tiêu chí, mục 9 A1–A2, mục 10 A2–H-OC); bằng chứng `docs/evaluation/UC4/` (chấm lại ở `score-audit/`).
  Anh chốt 10-12: I1 của H-OC tính 3/3 vì mã 400 khớp câu trả lời anh chọn ở Q-23. Báo cáo Markdown chưa có số bẫy
  8/9/9.
- File Excel là bằng chứng (anh chốt 12-12): `docs/evaluation/UC4-arms-comparison.xlsx`. Tạo lại: sửa dữ liệu trong
  `docs/evaluation/UC4/build_uc4_xlsx.py`, chạy `python docs/evaluation/UC4/build_uc4_xlsx.py
  docs/evaluation/UC4-arms-comparison.xlsx`, mở bằng Excel để tính lại công thức. Anh có sửa tay file (bảng hai cặp ở
  Tổng quan): so với file hiện tại trước khi tạo lại.
- Slide: artifact “So sánh A1, A2 và H-OC trên UC4”, https://claude.ai/artifact/BbgWeBbvtSCgR2mRtXxPMq, 30 trang, dàn
  bài `docs/evaluation/UC4-slide-outline.md`, ghi chú người trình bày trong từng slide. Anh có sửa tay trên trang:
  trước khi đăng lại phải so với bản trên trang. Chưa xem thử hiển thị (máy không có Playwright cài chung).
- Bản vẽ cho báo cáo đồ án (13-12, draw.io, khổ 1920×1080, bảng màu của slide anh): kiến trúc
  `../slide/SDLC_Harness_Kien_Truc.drawio` (agent ở giữa, Harness bao quanh, tầng lưu trữ riêng; anh đã sửa tay) và
  luồng `../slide/SDLC_Harness_Luong.drawio` (4 làn theo vai, 4 phase, 5 điểm duyệt). Sửa tiếp trên file `.drawio`,
  không tạo lại từ script; xuất PNG bằng `"/c/Program Files/draw.io/draw.io.exe" -x -f png -s 1.25 -o <png> <drawio>`.

**Run đang dừng (chỉ chạy tiếp khi anh yêu cầu).**

- **N6:** `.runtime/conduit-uc4-hoc-r6-retry2`, run `run_20261204_070928_39733d38`, dừng ở journal v251 sau S5, code
  `070694b`, luồng nghiệm thu `waiting_sa` ở `0f088fc`. Tiếp bằng `continue-run`, theo dõi bằng `watch_execution.py
  <dòng>` trong runtime. Diễn biến và phát hiện: `docs/evaluation/UC4/H-OC-r6/phase1-and-findings.md`.
- Run thử Phase 2 `run_20261208_160044_86479300` (`.runtime/uc4-design-blocking-r2`) ở `waiting_design_approval`.
- r4 (`.runtime/conduit-uc4-hoc-r4`) và r5 (`.runtime/conduit-uc4-hoc-r5`) đã đóng, chỉ làm bằng chứng; không chạy
  tiếp, không duyệt. Phát hiện P1–P48 của r5: `docs/evaluation/UC4/H-OC-r5/phase1-and-findings.md`.
- Bản sao đã chấm của A1/A2: `D:\eval-uc4\uc4-a1-full-r1`, `D:\eval-uc4\uc4-a2-full-r1`.

**Việc treo (anh chốt để sau).**

- R3.5: thay trang ops cũ bằng trang quản lý run H-OC (về sau vẫn cần ops) (D1–D7, `docs/maintenance/2026-12-01-h-oc-ops-dashboard-plan.md`).
- Lệnh `restart-design` cho H-OC (brief nháp `docs/maintenance/codex-tools/task-r3-1b-hoc-restart-design.md`, chưa giao).
- Đưa trạng thái và action H-OC sang Niko.
- P5 niêm phong test ẩn (agent Codex đọc được khắp máy); P28 cách chia nhóm khi các unit dùng chung file đăng ký route.
- Chưa rà prompt Phase 1: Requirement của H-OC trên UC4 có 23 câu hỏi và nghĩa vụ tự suy ra, cũng là nguồn làm Design
  phình.

## Quy tắc của owner

- **Commit và push:** hỏi trước khi commit và trước khi push. Không stage `docs/`, `.runtime/`, `sync/mock.py` (chỉ
  khác xuống dòng). Mỗi commit kiểm trong worktree sạch bằng `docs/maintenance/a-d-tools/clean_check.sh <tests>`: bản
  nhanh (import mọi module, `--help` mọi script, test phủ phần sửa). Không gọi `clean_check.sh` mà không truyền test
  (sẽ chạy cả repo).
- **Sửa Harness:** chỉ commit sau khi một run thật chứng minh, `clean_check.sh` xanh và owner duyệt. Tính năng mới chứng
  minh trước bằng test fake LLM. Riêng khai tử (gỡ rối, xóa code), anh chốt chứng minh bằng test + run fake H-OC.
- **Test:** chỉ chạy test phủ phần sửa. Bộ đầy đủ (khoảng 1.315 test, 23–25 phút, chạy ngoài sandbox) chỉ khi sửa
  đường dùng chung và owner muốn, hoặc một lần trước push. Không chạy hai lượt test cùng lúc, kể cả khi một run nền
  đang chạy. Codex chạy lệnh dưới user sandbox `CodexSandboxOffline`, test chậm 2–4 lần: giao Codex chỉ chạy test phủ
  phần sửa.
- **Run thật:** đọc kết quả từng bước trước bước sau; gặp lỗi đầu vào/đầu ra của Harness thì dừng và báo owner kèm số
  dòng và cách sửa chung. Không bao giờ duyệt checkpoint thay owner; chỉ duyệt khi owner nói rõ "duyệt".
- **Lỗi của agent:** nếu gate hoặc reviewer bắt được thì để Harness xử lý; nếu không bắt được thì đó là lỗi Harness: báo
  và đề xuất cách sửa chung. Không reject tay để lái run.
- **Validator/reviewer** luôn chạy effort cao; giảm chi phí bằng cách bỏ kiểm lại và dữ liệu thừa, không hạ effort.
- **Fail closed:** output rỗng, bị cắt, không parse được, lỗi transport hoặc sai hợp đồng hai lần là inconclusive: không
  sửa, không tạo checkpoint.
- **Không sửa artifact của run bằng tay.** Dùng owner action trước; recovery của driver chỉ cho việc owner action không
  làm được (kiểm điều kiện, backup `state.json` vào `audit/`, ghi vào `state.recoveries`, có dry run).
- **Phase 4 đóng băng Requirement, Design, Plan.** Design đã duyệt mâu thuẫn thì theo cách hiểu thỏa Requirement và ghi
  cả hai ID Design.
- **Requirement hơn Design:** QA chấm theo AC. Thiếu AC là `product_defect`; đạt AC mà khác Design là
  `design_deviation` (ghi cho owner, không gửi đi sửa).
- **Design ở run sau (owner 05-12):** ghi unit sản phẩm chịu trách nhiệm cho từng unit test; phép kiểm xuyên nhiều phần
  ghi rõ giao tích hợp. Reviewer Design soát lý do gán test theo hành vi.
- **Agent lượt dài bất thường** so với các agent song song là dấu hiệu Harness truyền thiếu ngữ cảnh hoặc tool lỗi: đọc
  lệnh của lượt đó ngay.
- **Run dừng vì lỗi:** chỉ phân tích và báo owner (lỗi gì, do Harness hay agent, bằng chứng, cách sửa chung), rồi chờ.
  Mọi bản sửa Harness trong run cần owner nói "đồng ý" trước khi dùng cho run; viết test trượt khi chưa sửa và qua khi
  đã sửa; ghi vào file phát hiện của run. Thấy run đang chạy trên bằng chứng sai (vd thiếu địa chỉ app) thì dừng tiến
  trình ngay rồi báo.
- **Sửa Harness giữa run:** mặc định chạy lại phần bị ảnh hưởng cho sạch (mỗi phần một phiên bản Harness), không duyệt
  output cũ để gate mới từ chối; nói rõ chi phí.
- **Vòng sửa hội tụ:** không ép reviewer nêu hết lỗi ở vòng 1; quan sát vòng sửa rồi mới sửa prompt/Harness/tool. Sửa
  output tối đa 2 lần, lần 2 chỉ kiểm bằng máy, lỗi còn lại ghi lại.
- **Không dựa vào owner nhúng tay giữa run:** Harness tự xử lý lỗ hổng đã biết bằng gate hoặc bước bắt buộc; chỉ dừng
  ở checkpoint cố định.
- **Năng lực model/API:** không khẳng định model làm được gì chỉ từ trí nhớ; kiểm docs và gọi thật một lần.
- **Lỗi có sẵn trong code cũ** mà tích hợp/closure gặp thì để vòng sửa xử lý, không coi là ngoài phạm vi.
- **Giao tiếp:** nói tiếng Việt đơn giản, xưng "em", gọi owner là "anh"; báo lỗi kèm đường dẫn/số dòng và cách sửa chung.

## Ranh giới Harness / Validator (bắt buộc)

- Harness chỉ chặn cứng những gì máy quyết định được: schema, kiểu, ID ổn định, endpoint hợp lệ, ánh xạ field đã khai báo,
  binding runtime/repo, tương thích ranh giới, đường đi liên thông, tính liên tục, một tương tác kết thúc quan sát được.
- Reviewer/Validator ngữ nghĩa sở hữu mọi phán đoán cần hiểu nghĩa của Requirement hay Design.
- Phép thử trước khi thêm gate: suy ra được từ artifact có kiểu mà không cần hiểu văn bản miền thì là luật Harness; cần
  hiểu nghĩa thì thuộc reviewer.
- Không sửa lỗi ngữ nghĩa bằng cách thêm từ khóa use case, tên component đoán mò, tên field áp đặt hay chuỗi
  `UI -> API -> business_rule -> data` cố định vào gate.
- Mọi điều kiện đầu ra kiểm được bằng máy của agent song song phải là tool tự kiểm do Harness cấp
  (`docs/sdlc-local/qa/self_check.py`, `docs/sdlc-local/turn_check.py`, `repair_check.py`), agent gọi trong phiên.

## Cách làm việc

- **Người dẫn** (agent làm việc trong checkout này, Codex hoặc Claude) đọc, sửa code Harness và điều khiển run theo các
  quy tắc trên. Khi giao Codex TUI viết một lát, người dẫn viết brief ở `docs/maintenance/codex-tools/task-*.md`, dán
  bằng `docs/maintenance/codex-tools/cx_send.ps1`, rồi review diff và chạy test phủ phần sửa.
- **Agent Codex của Harness** được dùng skill cá nhân của owner (`~/.codex/skills`, `~/.agents/skills`). Skill cần mạng
  hay cài package phải được Harness cài cố định và chỉ lệnh thay thế (ví dụ `modern-web-guidance` trong `qa-tools`).
- Mỗi run thật đọc: journal `hoc_execution/agent_events.jsonl`, `flow_v1.json`, `artifacts/codex_<vai>_<id>_{answer,
  commands,mcp,stderr}`, `hoc_gate_*`, `hoc_pipeline_*`, evidence `hoc_execution/qa|ux/<bước>/`. Suy nghĩ của Codex nằm
  trong `~/.codex/sessions/.../rollout-*-<thread_id>.jsonl` (thread id ở `codex_<vai>_session_v1.json`).

## Chạy run (Git Bash, từ thư mục repo)

```bash
source .runtime/<run-root>/env.sh        # ví dụ N6: .runtime/conduit-uc4-hoc-r6-retry2
R=<run_id>
python -m sdlc_harness.cli <action> --run-id $R --runtime-root "$SDLC_RUNTIME_ROOT_UC1" ...
```

- Harness tự gọi Codex CLI, Docker, Postgres và Playwright, nên phiên điều khiển cần quyền đầy đủ (không sandbox) hoặc
  owner tự chạy lệnh. Codex TUI và các agent Codex của Harness dùng chung hạn mức gói ChatGPT của owner. Không chạy run
  thật khi đang sửa code Harness trong cùng checkout.
- Cần Docker Desktop bật (Postgres theo run). Kiểm RAM trống trước SQ/SA/SU.
- Run mới trên Conduit: chép `env.sh` của N6 sang `.runtime/conduit-<uc>-r<n>`, trỏ `SDLC_RUNTIME_ROOT_UC1` vào đó,
  bỏ các khóa `SDLC_PHASE1_OPENCODE_*` (thừa, được bỏ qua), rồi `python -m sdlc_harness.cli start-or-get-run --dataset
  conduit --use-case <UC> --requested-by owner --sync-mode mock --runtime-root <root>`. Kiểm cổng Postgres theo run với
  `netsh interface ipv4 show excludedportrange protocol=tcp`.
- Owner action H-OC: `answer-markdown-questions --answered-by owner --answer Q-n=...` (câu bỏ trống lấy phương án đề
  xuất), `approve-checkpoint --checkpoint-id` (chỉ khi owner nói "duyệt"), `continue-run`, `rerun-qa [--from-commit]`,
  `rerun-qa-review`, `rerun-ux [--from-commit]`, `resume-execution`, `adjust-budget --budget-id
  hoc_qa_repairs|hoc_integration_repairs|hoc_ux_repairs --limit N`, `restart-execution`, `restart-plan`,
  `acceptance-lane --resume|--restart-step N|--restart-baseline --reason ...`. Mỗi action ghi vào `state.recoveries`.
- Mỗi `continue-run` chạy một công đoạn; dừng vì lỗi thì `resume-execution` (đọc cả lần dừng chỉ có trong sổ) rồi
  `continue-run`; SA/SQ làm lại bằng `rerun-qa` (epoch mới). Lệnh chạy lâu thì cho chạy nền và đọc journal thay vì chờ.
- Dừng một run đang chạy: kill cây tiến trình Harness (`taskkill /PID <python> /T /F`); `rerun-*` sau đó cất phần dở
  vào `audit/` rồi chạy lại sạch.

## Bẫy trên Windows

- Heredoc của Git Bash ăn dấu `\`: viết script bằng công cụ Write; sửa file theo byte bằng
  `docs/maintenance/h-oc-phase4-tools/patch_bytes.py`.
- Repo trộn LF và CRLF (`core.autocrlf=true`): giữ kiểu xuống dòng của từng file; `sed -i` làm mất CRLF.
- Đường dẫn có dấu tiếng Việt: agent gõ tay dễ sai (2026-12-01 Codex gõ "Д" Cyrillic trong "Dự án", lỗi os 267).
- `[WinError 5]` thoáng qua khi thay `state.json`: chạy lại lệnh.
- Không còn test hỏng sẵn. Hai ca hỏng chập chờn: ca 401 trong `tests/test_write_api.py` (quanh dòng 315) và
  `tests/test_hoc_qa.py::...test_control_server_serves_browser_slots_behind_its_token` (`WinError 10053`, khoảng 2/8
  lần). `test_timeout_kills_the_grandchild_that_holds_the_pipes` chỉ hỏng trong sandbox Codex.
- `ln -s` của Git Bash (không có quyền symlink) chép cả thư mục. Bản chép `.runtime` chứa junction trỏ về bản gốc:
  xóa bằng `cmd /c rmdir /s /q`, không dùng `rm -rf`.

## Bố cục package

- `workflows/` (chia theo phase, bản đồ và sơ đồ trạng thái ở `workflows/__init__.py`): dùng chung `graph.py` (trạng
  thái, lệnh hợp lệ), `run_intake.py` (tạo run, `get-status`, `sync-run`), `retirement.py` (lệnh còn cho run cũ),
  `phase_self_check.py`, `workspace_cleanup.py`; `requirement/gaps.py` (báo cáo khoảng trống Requirement),
  `requirement/legacy_session.py` (chỉ `get-status` của run H-API cũ đọc).
  Mỗi phase `requirement/`, `design/`, `plan/`, `execution/` có `workflow.py` (lệnh owner, checkpoint) và `flow.py`
  (vòng gọi agent). `execution/flow.py` chỉ còn `run` và `_Execution` ghép mixin theo stage: `base.py` (S0–S2),
  `wave.py` (S3), `integration.py` (S4), `final_review.py` (S5), `qa/stage.py` (SQ), `ux/stage.py` (SU),
  `checkpoint.py` (S6), `report.py` (số đo cho S6); `qa/` (SQ, cả `resources.py` đo RAM), `ux/` (SU); `engine/` máy
  dùng chung (`shared.py`, `journal.py`, `turns.py`, `locked_tests.py`, `e2e.py`, `merge_gate.py` gate typecheck/unit
  của merge queue); `agent_tools/` công cụ đưa cho agent (`turn_selfcheck.py`, `finding_edits.py`, `seed_tool.py`);
  `acceptance/` (luồng nghiệm thu, SA); `assets/` (script `.ts.txt`, `.cjs` chép vào H).
- `agents/` (chia theo phase, bản đồ phase → vai → file ở `agents/__init__.py`): `requirement/` (`trace.py`,
  `source_tools.py`, `answers.py`, prompt), `design/` (`trace.py`, `self_check.py`, prompt), `plan/` (`task_graph.py`,
  `planner.py`, prompt), `execution/` (`packets.py`, `qa_packets.py`, `ux_packets.py`, `merge_queue.py`,
  `agent_state.py`).
- `workers/` (trước là `llm/`): `codex.py` (Codex worker), `command_rules.py` (G15: lệnh agent không được chạy),
  `phase.py` (ghim worker Phase 1–3 theo run), `step_review.py`, `answers.py` (kiểu kết quả, đọc JSON).
- `application/`: command, settings, dispatch dùng chung cho CLI/HTTP; `action_specs.py` là danh sách action.
  `interfaces/`: `cli.py`, `http.py` (API `/api/v1`); `ops/`: trang ops cũ (viết lại cho H-OC ở R3.5, vẫn cần); `operations/`: hàng đợi
  operation bền vững.
- `verification/` (`runner.py` chạy stage, `run_scoped_env` DB riêng theo run; `seed_spec.py` chạy spec cần dữ liệu
  riêng, cũng được chép vào H thành `run_finding.py`; `policy.py` stage nào chạy theo profile đã ghim), `profiles/`
  (khai báo profile, manifest, snapshot), `workspaces/` (`manager.py` worktree theo run, `agent_worktrees.py` worktree
  theo agent), `repo_context/` (`manifests.py` đọc npm workspace),
  `storage/` (`locks.py`: `RuntimeActionLock` và lớp con `WorkspaceFileLock`), `events/`, `sources/`: lõi dùng chung.
- `core/`: module lá `errors`, `coerce`, `console`, `run_state`, `process` (`run_bounded`, `kill_process_tree`: chạy
  lệnh con có giới hạn và dừng cả cây tiến trình) không import package khác của Harness; `config`, `config_schema`,
  `runtime_config` đọc `profiles`. `core/__init__.py` chỉ export `HarnessError` (import `Settings` từ `core.config`).
- `sync/`: Jira/Confluence/GitHub (giữ theo quyết định D2).

## Tài liệu

`docs/` là tài liệu local, không commit.

- Plan đang hiệu lực: `docs/maintenance/2026-11-26-h-oc-phase1-markdown-first-plan.md`, `...-phase2-design-plan.md`,
  `2026-11-27-h-oc-phase3-plan-graph.md`, `2026-11-27-h-oc-phase4-execution-plan.md`, `2026-11-29-h-oc-qa-per-sc-plan.md`,
  `2026-11-29-h-oc-ux-stage-plan.md`, `2026-11-29-g15-review.md`, `2026-12-03-h-oc-test-first-plan.md`,
  `2026-12-01-h-oc-ops-dashboard-plan.md`. Khai tử (đã xong): `2026-12-01-h-api-retirement-execution-plan.md`.
- Bằng chứng và số đo: `docs/evaluation/UC4/H-OC-r4/` … `H-OC-r6/`; so sánh ba bên `docs/evaluation/UC4-arms-comparison.md`
  (cùng `.xlsx`), cấu hình A1/A2 `docs/evaluation/UC4-codex-arms.md`, nhật ký câu hỏi `docs/evaluation/UC4-question-log.md`.
- Đã khai tử (lịch sử): `docs/archive/h-api/` (Phase 1–4, platform API/dashboard, role-specific agent loop của H-API),
  `docs/archive/opencode/tools/` (tool điều khiển OpenCode), bản đầy đủ của hai file AGENTS ngày 13-12 trong
  `docs/archive/`.

## Ranh giới với Niko

Niko_Agent là lớp hội thoại. SDLC_Harness sở hữu source intake, mọi phase, state, artifact, checkpoint và tool sync.
Niko chỉ gọi action qua HTTP API (`niko/sdlc/`), đọc JSON trạng thái và trả lời người dùng; không đọc Jira, không ghi
artifact, không sync thay Harness. Niko hiện chỉ biết status và action của H-API cũ; trên run mới, các action riêng
của H-API bị từ chối. Status H-OC (`hoc_executing`, `waiting_hoc_base_review`, `waiting_hoc_execution_review`,
`hoc_execution_approved`) và action `answer_markdown_questions`, `rerun_qa`, `rerun_ux`, `resume_execution`,
`restart_execution`, `restart_plan` chưa đưa sang Niko (hoãn tới sau trang quản lý run H-OC). Niko không gửi
`llm_mode` (đã kiểm 13-12), nên việc bỏ `--llm-mode` không làm hỏng lời gọi của Niko. Lệnh CLI có side effect mặc
định `--sync-mode mock`; chỉ dùng `real` khi chủ ý. Harness không bao giờ merge PR hay bật auto-merge.
