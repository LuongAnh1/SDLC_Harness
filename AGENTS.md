# SDLC Harness Working Context

Khi làm việc trong repo này, nói tiếng Việt với chủ dự án, tự xưng là "em" và gọi người dùng là "anh". Giải thích bằng
tiếng Việt đơn giản.

Đọc mục "Việc đang làm" trước. Bản trước khi viết gọn: `docs/archive/AGENTS-harness-2026-12-15.md` (diễn biến đợt sắp
xếp lại B1–B10, khai tử H-API theo từng commit) và `docs/archive/AGENTS-harness-2026-12-13.md` (N6, r4, r5, báo cáo UC4,
quyết định cũ); bằng chứng và số đo ở `docs/`. Sau mỗi phiên làm việc, cập nhật mục "Việc đang làm" của file này, và mục
"Session Handoff: SDLC_Harness" của `../Niko_Agent/AGENTS.md` khi trạng thái chung đổi.

## Repo này là gì

- **SDLC_Harness** là workflow execution harness của đồ án: giữ state, artifact, checkpoint, journal và điều khiển agent
  đi từ use case tới code đã kiểm. **Niko_Agent** là lớp hội thoại (Telegram), chỉ gọi Harness qua HTTP và đọc JSON
  trạng thái; việc đưa trạng thái H-OC sang Niko đang hoãn.
- **Chỉ còn H-OC:** Harness điều khiển Codex CLI ở mọi phase. H-API (vòng tool-call qua DeepSeek API) và OpenCode đã
  khai tử (13-12-2026); code cũ còn trong lịch sử git.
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

## Việc đang làm (cập nhật 15-12-2026)

**Sắp xếp lại mã nguồn B1–B10 (13–15-12): xong.** Owner chốt dừng ở B10. Plan và kết quả từng bước:
`docs/maintenance/2026-12-14-package-layout-plan.md`; brief giao Codex: `docs/maintenance/codex-tools/task-*.md`.

- B1–B9 đã vào `main` (PR #9, PR #10; `main` ở `8641b24`). B10 (xếp `tests/` theo package và phase, README cây thư
  mục) commit `b5c3c0f`, PR #11 đã merge vào `main` (15-12).
- Bộ đầy đủ trên B10 (15-12, ngoài sandbox): 1.313 qua, 5 bỏ qua, 0 hỏng (36 phút 32 giây); danh sách 1.318 test giống
  hệt trước B10.

**Làm tiếp: trang ops** (sau B10, trước Niko). Plan `docs/maintenance/2026-12-15-ops-plan.md` (thay plan 01-12, giữ
quyết định cũ), lát O0–O7; O0 là bản kê phiên bản (commit Harness, cấu hình, prompt) ghim vào run. Owner chốt 15-12:
prompt sửa lưu trong runtime, có phiên bản, có nút xuất ra repo; điểm AC chỉ cho run bật luồng nghiệm thu; chi phí chỉ
token + phút, chia theo model (lấy từ sự kiện `codex_call_completed` trong `events.jsonl`). Anh duyệt plan 16-12.
  O0 chia hai: O0a bản kê phiên bản + ghim prompt Phase 1–3 (brief `docs/maintenance/codex-tools/task-o0a-run-manifest.md`,
  prompt `prompt-o0a.txt`), O0b kho prompt sửa. Nhánh `feature/ops-o0` (từ `main` `1d7d278`).

**Niko:** commit `5436304` (15-12, chưa push, nhánh `feature/niko-harness-memory-ops`; trước đó `54a693c` cũng chưa
push): test `tests/test_sdlc_api_process_integration.py` chạy `-m sdlc_server` và **skip cả lớp** vì không còn LLM fake
(`start` sẽ gọi Codex thật) và test còn mô tả luồng H-API. Viết lại khi đưa H-OC sang Niko.

**Phiên Codex TUI đang dùng (16-12):** cửa sổ handle `198030` (tab "SDLC_Harness"), rollout
`~/.codex/sessions/2026/12/16/rollout-2026-12-16T07-55-25-01a27c58-d27c-7aa1-8ce3-9e9757f028e6.jsonl`.

**O0 (16-12):** O0a commit `864c9c8` (bản kê phiên bản mỗi phase, prompt Phase 1–3 ghim theo run; `clean_check.sh` xanh
98 test), O0b commit `b41d6b6` (kho prompt sửa có phiên bản cạnh cấu hình runtime; 108 test qua). Đã push, PR #12
vào `main` chờ anh merge (bộ đầy đủ 16-12: 1.326 qua, 5 bỏ qua, 0 hỏng). Chứng minh bằng run thật
`.runtime/conduit-uc4-o0-r1` (run `run_20261216_020737_47a47ad6`, dừng khi Reviewer đã nhận draft Phase 1; chỉ làm bằng
chứng): bản kê đúng, lượt draft và review nhận nguyên văn prompt đã ghim. Bản kê Phase 2–4, restart,
`prompt_version_stale`, export: chỉ test fake che.

**O1 (16-12), nhánh `feature/ops-o1` (tách từ `feature/ops-o0`), chưa push:** trang ops mới chỉ đọc ở `/ops` (trang cũ
`/` giữ tới O7). Cách bật server và xem trang: README mục "HTTP API và Niko".
- O1a `a8a65a5`: read model `application/hoc_read.py`, cấu hình `SDLC_OPS_RUNTIME_ROOTS`, route `ops/roots|runs`,
  `runs/{id}/hoc|cost|manifest|files`, `hoc/journal|turns`.
- O1b `43958a3`: khung trang, Runs, tiêu đề run, tab Tổng quan, Chi phí, Nhật ký, Lượt, Phiên bản, File.
- O1c `91e75e5`: tab Requirement, Design, Plan, Artifact (Markdown render có escape, nhóm phiên bản, so hai bản, dấu
  khóa checkpoint, tải bản gốc); route `hoc/phases/<phase>`, `hoc/diff`. Người dẫn sửa thêm: diff từng bị cắt ở 4.000
  ký tự (lỗi của brief), nay giới hạn bằng giới hạn đọc file (5 MiB).
- Kiểm mỗi lát: `clean_check.sh tests/server tests/application tests/test_import_contracts.py` (114 test ở O1c),
  `o1c_smoke.py` (server thật trên r4, N6, o0-r1), chụp màn hình bằng `node docs/maintenance/codex-tools/ops_shots.cjs
  <base> <token> <thư mục>` (Playwright trong `node_modules` của Conduit). Brief: `task-o1a|o1b|o1c-*.md`.
- **Làm tiếp: O1d** tab Thực thi theo stage (S0–S2, S3, S4, S5, SQ, SA, SU, S6; plan 01-12 mục 2 bảng "Tab con của
  Thực thi"), rồi push `feature/ops-o0` + `feature/ops-o1` (hỏi anh; bộ đầy đủ một lần trước push) và O2 Cấu hình.
  Việc nhỏ ghi lại: khung so hai bản ở tab Artifact nằm dưới bài Markdown dài (nên đưa lên trên hoặc ẩn bài khi so);
  cột run id/trạng thái ở bảng Runs ngắt dòng giữa chữ; header `hoc` của N6 nặng 76 KB và được hỏi lại 5 giây một lần
  khi run chạy (danh sách artifact theo phase nằm trong header).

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
  trước khi đăng lại phải so với bản trên trang.
- Bản vẽ cho báo cáo đồ án (draw.io, khổ 1920×1080, bảng màu của slide anh): kiến trúc
  `../slide/SDLC_Harness_Kien_Truc.drawio` (agent ở giữa, Harness bao quanh, tầng lưu trữ riêng; anh đã sửa tay) và
  luồng `../slide/SDLC_Harness_Luong.drawio` (4 làn theo vai, 4 phase, 5 điểm duyệt). Sửa tiếp trên file `.drawio`,
  không tạo lại từ script; xuất PNG bằng `"/c/Program Files/draw.io/draw.io.exe" -x -f png -s 1.25 -o <png> <drawio>`.

**Run đang dừng (chỉ chạy tiếp khi anh yêu cầu).**

- **N6:** `.runtime/conduit-uc4-hoc-r6-retry2`, run `run_20261204_070928_39733d38`, dừng ở journal v251 sau S5, code
  `070694b`, luồng nghiệm thu `waiting_sa` ở `0f088fc`. Tiếp bằng `continue-run`, theo dõi bằng `watch_execution.py
  <dòng>` trong runtime. Diễn biến và phát hiện: `docs/evaluation/UC4/H-OC-r6/phase1-and-findings.md`. Sắp xếp lại code
  không đổi chuỗi lưu trong state/artifact/journal; launcher trong `audit/` của run cũ giữ đường dẫn module cũ (không
  chạy lại), launcher đang dùng được sinh lại mỗi lượt, nên N6 chạy tiếp được.
- Run thử Phase 2 `run_20261208_160044_86479300` (`.runtime/uc4-design-blocking-r2`) ở `waiting_design_approval`.
- r4 (`.runtime/conduit-uc4-hoc-r4`) và r5 (`.runtime/conduit-uc4-hoc-r5`) đã đóng, chỉ làm bằng chứng; không chạy
  tiếp, không duyệt. Phát hiện P1–P48 của r5: `docs/evaluation/UC4/H-OC-r5/phase1-and-findings.md`.
- Bản sao đã chấm của A1/A2: `D:\eval-uc4\uc4-a1-full-r1`, `D:\eval-uc4\uc4-a2-full-r1`.

**Việc treo (anh chốt để sau).**

- Lệnh `restart-design` cho H-OC (brief nháp `docs/maintenance/codex-tools/task-r3-1b-hoc-restart-design.md`, chưa giao).
- Đưa trạng thái và action H-OC sang Niko (sau trang ops).
- Ý tưởng, làm sau trang ops: ba kiểu luồng theo độ khó (đầy đủ, review cuối, một lượt;
  `docs/maintenance/2026-12-15-adaptive-route-idea.md`); giai đoạn đầu xác định stack của repo đích
  (`docs/maintenance/2026-12-15-stack-onboarding-idea.md`).
- Không tách `storage/` và `repo_context/` thành package riêng (owner 15-12; lý do và cách làm nếu cần ở plan package
  mục 5).
- P5 niêm phong test ẩn (agent Codex đọc được khắp máy); P28 cách chia nhóm khi các unit dùng chung file đăng ký route.
- Chưa rà prompt Phase 1: Requirement của H-OC trên UC4 có 23 câu hỏi và nghĩa vụ tự suy ra, cũng là nguồn làm Design
  phình.

## Quy tắc của owner

- **Commit và push:** hỏi trước khi commit và trước khi push. Không stage `docs/`, `.runtime/`. Mỗi commit kiểm trong
  worktree sạch bằng `docs/maintenance/a-d-tools/clean_check.sh <tests>`: bản nhanh (import mọi module, `--help` mọi
  script, test phủ phần sửa). Không gọi `clean_check.sh` mà không truyền test (sẽ chạy cả repo).
- **Sửa Harness:** chỉ commit sau khi một run thật chứng minh, `clean_check.sh` xanh và owner duyệt. Tính năng mới chứng
  minh trước bằng test fake LLM. Gỡ rối, xóa code, sắp xếp lại: chứng minh bằng test (+ run fake H-OC khi đụng luồng).
- **Test:** chỉ chạy test phủ phần sửa. Bộ đầy đủ (khoảng 1.320 test, 25–35 phút, chạy ngoài sandbox) chỉ khi sửa
  đường dùng chung và owner muốn, hoặc một lần trước push. Không chạy hai lượt test cùng lúc, kể cả khi một run nền
  hay Codex đang chạy test. Codex chạy lệnh dưới user sandbox `CodexSandboxOffline`, test chậm 2–4 lần: giao Codex chỉ
  chạy test phủ phần sửa.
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
  quy tắc trên.
- **Giao Codex TUI một lát:** viết brief ở `docs/maintenance/codex-tools/task-*.md` và một prompt ngắn `prompt-*.txt`,
  dán bằng `docs/maintenance/codex-tools/cx_send.ps1 -Handle <h> -Files <prompt>` (chụp màn hình kiểm), rồi
  `-Keys "{ENTER}"`. Chờ bằng `cx_wait_rollout.py <rollout>` chạy nền (thoát khi `task_complete` hoặc `turn_aborted`; phiên
  mới chỉ sinh rollout sau tin đầu tiên; owner tự ngắt rồi gõ "tiếp tục" thì gắn lại). **Chạy thử mọi lệnh kiểm của brief
  trên HEAD trước khi giao** (B7 bị BLOCKED vì hai lệnh kiểm sai; `git grep` kiểm file mới phải có `--untracked`). Codex không `git mv` được (sandbox chặn
  `.git/index.lock`): người dẫn stage, git tự nhận rename.
- **Kiểm một lát chuyển code:** `docs/maintenance/codex-tools/check_execution_moves.py --root <pkg>…` so AST mọi định
  nghĩa với HEAD (`--rename old=new`, `--strip-module <file>` khi nơi gọi đổi từ `module.x` sang import thẳng; cần
  `--root sdlc_harness` để có `_Execution`); `check_shadowed_imports.py` bắt biến cục bộ che tên vừa import;
  `check_docstring_only.py`, `check_docstring_names.py` (chỉ lập danh mục từ `sdlc_harness`). Test patch tên module phải
  patch ở mọi module đọc tên đó (ví dụ `_FIX_BUDGET` ở `engine.journal`, `wave`, `qa.stage`, `ux.stage`).
- **Agent Codex của Harness** được dùng skill cá nhân của owner (`~/.codex/skills`, `~/.agents/skills`). Skill cần mạng
  hay cài package phải được Harness cài cố định và chỉ lệnh thay thế (ví dụ `modern-web-guidance` trong `qa-tools`).
- Mỗi run thật đọc: journal `hoc_execution/agent_events.jsonl`, `flow_v1.json`, `artifacts/codex_<vai>_<id>_{answer,
  commands,mcp,stderr}`, `hoc_gate_*`, `hoc_pipeline_*`, evidence `hoc_execution/qa|ux/<bước>/`, chi phí từng lượt ở
  `events.jsonl` (`codex_call_completed`: model, effort, vai, phase, token, giây). Suy nghĩ của Codex nằm trong
  `~/.codex/sessions/.../rollout-*-<thread_id>.jsonl` (thread id ở `codex_<vai>_session_v1.json`).

## Chạy run (Git Bash, từ thư mục repo)

```bash
source .runtime/<run-root>/env.sh        # ví dụ N6: .runtime/conduit-uc4-hoc-r6-retry2
R=<run_id>
python -m sdlc_harness.cli <action> --run-id $R --runtime-root "$SDLC_RUNTIME_ROOT_UC1" ...
```

- Harness tự gọi Codex CLI, Docker, Postgres và Playwright, nên phiên điều khiển cần quyền đầy đủ (không sandbox) hoặc
  owner tự chạy lệnh. Codex TUI và các agent Codex của Harness dùng chung hạn mức gói ChatGPT của owner. Không chạy run
  thật khi đang sửa code Harness trong cùng checkout. Không còn LLM fake ngoài test: `start` một run qua CLI hay server
  là gọi Codex thật.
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
- Server API (cho Niko và trang ops): `python -m sdlc_server`. Đồng bộ checkpoint của run H-API cũ:
  `python -m sdlc_sync sync-run --run-id R`.
- Run cũ: run H-API (state không có `requirement_opencode_flow`) chỉ còn `get-status`, `sync-run`,
  `cleanup-run-workspace`, lệnh khác trả `h_api_run_retired`; run ghim OpenCode trả `phase_worker_pin_invalid` (Phase 1–3)
  hoặc `hoc_worker_unavailable` (Phase 4). Không đổi tên trường state có chữ "opencode" (dùng để nhận biết H-OC).
  `config.json` của runtime còn khóa đã bỏ thì bỏ qua (`_RETIRED_KEYS` trong `core/runtime_config.py`).

## Bẫy trên Windows

- Heredoc của Git Bash ăn dấu `\`: viết script bằng công cụ Write; sửa file theo byte bằng
  `docs/maintenance/h-oc-phase4-tools/patch_bytes.py`.
- Repo trộn LF và CRLF (`core.autocrlf=true`): giữ kiểu xuống dòng của từng file; `sed -i` làm mất CRLF.
- Đường dẫn có dấu tiếng Việt: agent gõ tay dễ sai (2026-12-01 Codex gõ "Д" Cyrillic trong "Dự án", lỗi os 267).
- `[WinError 5]` thoáng qua khi thay `state.json`: chạy lại lệnh.
- Không còn test hỏng sẵn. Hai ca hỏng chập chờn: ca 401 trong `tests/server/test_write_api.py` (quanh dòng 315) và
  `tests/execution/test_qa.py::test_control_server_serves_browser_slots_behind_its_token` (`WinError 10053`, khoảng 2/8
  lần). `test_timeout_kills_the_grandchild_that_holds_the_pipes` chỉ hỏng trong sandbox Codex.
- `ln -s` của Git Bash (không có quyền symlink) chép cả thư mục. Bản chép `.runtime` chứa junction trỏ về bản gốc:
  xóa bằng `cmd /c rmdir /s /q`, không dùng `rm -rf`.

## Bố cục package

Ba package ở gốc repo, phụ thuộc một chiều `sdlc_server` → `sdlc_sync` → `sdlc_harness` (engine không bao giờ import
hai package kia). Luật tầng kiểm bằng `tests/test_import_contracts.py::test_packages_import_only_lower_layers`; package
mới phải được xếp tầng trong `_LAYERS`.

- **`sdlc_harness/`** (engine), từ dưới lên:
  - `core/`: module lá `errors`, `coerce`, `console`, `run_state`, `process` (`run_bounded`, `kill_process_tree`) không
    import package khác; `config`, `config_schema`, `runtime_config` đọc `profiles`.
  - `profiles/` (khai báo profile dự án và ngôn ngữ, manifest repo đích, snapshot ghim vào run); `storage/` (state,
    artifact, khóa `RuntimeActionLock`/`WorkspaceFileLock`) và `events/` cùng tầng; `sources/` (nguồn UC, Jira);
    `verification/` (`registry.py` danh mục lệnh đã duyệt, `runner.py`, `run_scoped_env` DB riêng theo run,
    `seed_spec.py` cũng chép vào H thành `run_finding.py`, `policy.py`); `workspaces/` (`manager.py` worktree theo run,
    `agent_worktrees.py` theo agent, `github.py` đọc PR cho dọn workspace); `repo_context/` (đọc code TypeScript/npm
    của repo đích: CodeGraph, route, `package.json`, dữ kiện cho Plan, lần import).
  - `workers/`: `codex.py` (Codex worker), `command_rules.py` (G15), `phase.py` (ghim worker Phase 1–3), `step_review.py`,
    `answers.py`.
  - `agents/` (theo phase, bản đồ ở `agents/__init__.py`): `requirement/`, `design/`, `plan/` (`task_graph.py`,
    `planner.py`), `execution/` (`turn.py`, `scope.py`, `review.py`, `findings.py`, `answers.py`, `qa.py`, `ux.py`); prompt
    Phase 1–3 ở `agents/<phase>/prompts/`.
  - `workflows/` (theo phase, bản đồ ở `workflows/__init__.py`): dùng chung `graph.py`, `run_intake.py` (tạo run,
    `get-status`), `retirement.py`, `phase_self_check.py`, `workspace_cleanup.py`. Mỗi phase có `workflow.py` (lệnh owner,
    checkpoint) và `flow.py` (vòng gọi agent). `execution/flow.py` ghép mixin theo stage: `base.py` (S0–S2), `wave.py`
    (S3), `integration.py` (S4), `final_review.py` (S5), `qa/stage.py` (SQ), `ux/stage.py` (SU), `checkpoint.py` (S6),
    `report.py`; `engine/` máy dùng chung (`shared.py`, `journal.py`, `turns.py`, `locked_tests.py`, `e2e.py`,
    `merge_queue.py`, `merge_gate.py`, `agent_state.py`); `agent_tools/` công cụ đưa cho agent; `acceptance/` (SA);
    `assets/` (script chép vào H).
  - `application/` (command, settings, dispatch dùng chung cho CLI/HTTP; `action_specs.py`; `ApplicationService(commands=…)`
    nhận lệnh đăng ký từ ngoài như `sync-run`); `cli.py` (`python -m sdlc_harness.cli`).
- **`sdlc_sync/`**: đồng bộ checkpoint Jira/Confluence, chỉ hiểu artifact của run H-API cũ (run H-OC nhận
  `sync_not_ready`); server và `python -m sdlc_sync` đăng ký lệnh `sync-run`; `SDLC_SYNC_ENABLED` tắt được.
- **`sdlc_server/`**: `http.py` (API `/api/v1` cho Niko), `operations/` (hàng đợi operation bền vững), `dashboard/` (trang
  ops cũ của H-API, viết lại theo plan ops).
- **`tests/`** theo package và phase (`core/`, `profiles/`, …, `requirement/`, `design/`, `plan/`, `execution/`,
  `acceptance/`, `server/`, `sync/`, `workflows/` có `test_intake.py` và `test_fake_chain.py`); gốc chỉ còn
  `test_import_contracts.py` và helper (`_support.py` có `REPO_ROOT`, `FIXTURES`). Marker integration/journey đặt theo
  đường dẫn trong `conftest.py`.

## Tài liệu

`docs/` là tài liệu local, không commit.

- Plan đang hiệu lực: `docs/maintenance/2026-11-26-h-oc-phase1-markdown-first-plan.md`, `...-phase2-design-plan.md`,
  `2026-11-27-h-oc-phase3-plan-graph.md`, `2026-11-27-h-oc-phase4-execution-plan.md`, `2026-11-29-h-oc-qa-per-sc-plan.md`,
  `2026-11-29-h-oc-ux-stage-plan.md`, `2026-11-29-g15-review.md`, `2026-12-03-h-oc-test-first-plan.md`,
  `2026-12-15-ops-plan.md`. Đã xong: `2026-12-01-h-api-retirement-execution-plan.md`,
  `2026-12-14-package-layout-plan.md`. Ý tưởng: `2026-12-15-adaptive-route-idea.md`,
  `2026-12-15-stack-onboarding-idea.md`.
- Bằng chứng và số đo: `docs/evaluation/UC4/H-OC-r4/` … `H-OC-r6/`; so sánh ba bên `docs/evaluation/UC4-arms-comparison.md`
  (cùng `.xlsx`), cấu hình A1/A2 `docs/evaluation/UC4-codex-arms.md`, nhật ký câu hỏi `docs/evaluation/UC4-question-log.md`.
- Đã khai tử (lịch sử): `docs/archive/h-api/`, `docs/archive/opencode/tools/`, các bản AGENTS cũ trong `docs/archive/`.

## Ranh giới với Niko

Niko_Agent là lớp hội thoại. SDLC_Harness sở hữu source intake, mọi phase, state, artifact, checkpoint và tool sync.
Niko chỉ gọi action qua HTTP API (`niko/sdlc/`), đọc JSON trạng thái và trả lời người dùng; không đọc Jira, không ghi
artifact, không sync thay Harness. Niko hiện chỉ biết status và action của H-API cũ; trên run mới, các action riêng
của H-API bị từ chối. Status H-OC (`hoc_executing`, `waiting_hoc_base_review`, `waiting_hoc_execution_review`,
`hoc_execution_approved`) và action `answer_markdown_questions`, `rerun_qa`, `rerun_ux`, `resume_execution`,
`restart_execution`, `restart_plan` chưa đưa sang Niko (hoãn tới sau trang ops). Lệnh có side effect mặc định
`sync_mode` mock; chỉ dùng `real` khi chủ ý. Harness không bao giờ merge PR hay bật auto-merge.
