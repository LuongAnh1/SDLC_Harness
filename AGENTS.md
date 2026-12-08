# SDLC Harness Working Context

Khi làm việc trong repo này, nói tiếng Việt với chủ dự án, tự xưng là "em" và gọi người dùng là "anh". Giải thích bằng
tiếng Việt đơn giản.

Đọc mục "Việc đang làm" trước. Lịch sử dài (các run, số đo, quyết định cũ) nằm trong `../Niko_Agent/AGENTS.md` (mục
"Session Handoff: SDLC_Harness") và `docs/`. Sau mỗi phiên làm việc, cập nhật cả hai file nếu trạng thái đổi.

## Repo này là gì

- **SDLC_Harness** là workflow execution harness của đồ án: giữ state, artifact, checkpoint, journal và điều khiển agent
  đi từ use case tới code đã kiểm. **Niko_Agent** là lớp hội thoại (Telegram), chỉ gọi Harness và đọc JSON trạng thái;
  việc đưa trạng thái H-OC sang Niko đang hoãn.
- **H-OC là dòng chính:** Harness điều khiển agent CLI (OpenCode + DeepSeek ở Phase 1–3, Codex CLI ở Phase 4). **H-API**
  (Harness tự chạy vòng tool-call qua DeepSeek API) đang được khai tử; không thêm tính năng mới cho H-API.
- Target thật: `../SDLC_Target_Conduit` (Conduit: Express 5 + Prisma 7 + Postgres, React 19 + Vite). Run dùng worktree
  riêng `../SDLC_Target_Conduit-worktrees/<run_id>` (gọi là H).

```text
UC text
 -> Phase 1 Requirement (markdown_first_v3): draft -> frame check -> review -> owner trả lời câu chặn một lượt
    -> answered review -> requirement_trace_v1 -> checkpoint
 -> Phase 2 Design (design_markdown_v1): unit U-n (Files, Serves, Uses), DD-n -> review B' song song -> <= 2 revise
    -> checkpoint
 -> Phase 3 Plan: DAG task từ Design + repo facts -> base task, nhóm, LPT trên k agent -> một lượt Planner -> checkpoint
    (duyệt Plan = ghim config Phase 4, bắt đầu S0)
 -> Phase 4 H-OC (Codex): S0-S2 base + checkpoint base -> S3 k agent, merge queue sau gate typecheck/unit (mode B;
    mode A: k = 1) -> S4 tích hợp + pipeline -> S5 reviewer-final, mỗi finding có test đỏ rồi xanh
    -> SQ QA theo SC (nhóm <= 3 SC, song song theo RAM đo được, reviewer-qa chấm từng SC/AC)
    -> SU UX (chỉ mode B, tắt mặc định): U0 evidence + axe -> U1 reviewer-ux -> U2 agent ux sửa web
       -> U3 journeys + pipeline -> U4 recheck -> ux_evidence_v1.html
    -> S6 báo cáo -> checkpoint cuối -> hoc_execution_approved
```

## Việc đang làm (cập nhật 09-12-2026)

Mục 10.4 đã đối chiếu thời gian và token với nhật ký Codex chính thức. A1 mất 13′05″, A2 mất 59′06″ kể cả chờ. Theo yêu cầu của anh, công sức người dùng là số lần tác động tối thiểu theo quy trình, tính cả lượt đầu: A1 là 1, A2 là 5. Lượt trả lời 14 câu của A2 đồng thời duyệt bước kế tiếp.

Mục 10.3 và bảng 2b của `docs/evaluation/UC4-question-log.md` đã đối chiếu I1–I3 và N1–N5 cho A1/A2 Codex. Cả hai khớp ba phép thử I ban đầu. A1 chỉ khớp một phần I1 khi xét thêm tiêu đề toàn khoảng trắng và yêu cầu chỉ gửi trường tiêu đề. A2 ghi rõ và làm đúng cả năm quyết định N. Phần hồi quy vẫn để ngoài báo cáo, bằng chứng ở `docs/evaluation/UC4/regression-results.json`.

Mục 10.2 so số test và độ phủ hành vi trên 24 AC chính thức. A1 thêm 0 unit, 3 Playwright; A2 thêm 15 unit, 11 Playwright, sửa kỳ vọng 1 ca cũ. Chạy lại bộ test sản phẩm trên DB riêng cho kết quả 226/226 và 12/12 ở A1, 241/241 và 20/20 ở A2. Bảng đủ/một phần/chưa kiểm cho A1 là 1/17/6, A2 là 5/18/1. Có dẫn chứng từng AC trong `docs/evaluation/UC4-test-coverage.md`. Cả hai thiếu ca Alice đăng nháp mẫu rồi nạp lại.

Mục 6.2 của báo cáo liệt kê 29 ca, giữ 24 mã ban đầu và đánh số AC-25 đến AC-29 cho S6, D1, D5, D6, D7. Mục 10 dùng cùng mẫu số 29, ghi nguyên nhân và bằng chứng của sáu ca A1 trượt cùng một ca A2 trượt (AC-25).

Owner đã duyệt adapter A1/A2. Đã chấm hai bản sao ghim theo diff cuối, A1 trước rồi A2, DB độc lập và T18 chạy riêng. Bộ 24 AC ở manifest `644c99ff` cho A1 23/24 (trượt U4 vì khách bị chuyển về trang chủ), A2 24/24. Sáu ca bổ sung đầu cho cùng 5/6, cùng lỗi Feed ở AC-13. Đối chiếu tiếp 16 AC A2 và 15 AC H-OC, kiểm chín tình huống trên hai bản sao. A1 5/9, A2 9/9. D1 cho thấy A1 còn 0 nháp mẫu sau khi Alice đăng rồi nạp lại. D5 cho thấy phép thử I1 ban đầu bỏ sót việc A1 chấp nhận tiêu đề toàn khoảng trắng. Hai khác biệt còn lại là phân trang nháp riêng và liên kết cũ sau đăng. Kiểm cả Feed ở AC-13 và D1 ở AC-21 sẽ cho A1 21/24, A2 23/24. Số này là đối chiếu sau chấm. Điểm và bằng chứng chính thức ở mục 10 của `docs/evaluation/UC4-arms-comparison.md`. N6 vẫn dừng.

### Phase 2 thử lại từ kết quả hợp nhất — đã đến checkpoint lúc 23:35 ngày 08-12

Run riêng `run_20261208_160044_86479300` dừng ở `waiting_design_approval`. Vòng hai xác nhận 9/10 block cũ đã sửa.
Designer nhận F-4 còn lại và ba block F-24, F-25, F-26, rồi nộp bản cuối và ghi cả bốn là `fixed`.
Checkpoint giữ bốn mã với `reviewed: false` vì đã đủ hai lượt sửa, cùng 14 ghi chú minor. Bản Design qua kiểm tra
cấu trúc và đối chiếu trace, có 26 unit, 7 quyết định thiết kế và 15 đường đi kịch bản. Dung lượng qua ba bản là
46.528 → 51.094 → 60.973 byte. Chờ owner duyệt. Đã đối chiếu trực tiếp bản cuối với A2, kết quả ở mục 9.2
của `docs/evaluation/UC4-arms-comparison.md`. H-OC nhỉnh hơn ở luồng đăng từ hai tab, địa chỉ dành cho bảng tin
và bảo vệ nội dung nháp khi đổi tài khoản. Đây là lần đọc trực tiếp, khác lượt chấm mù trên Design N6 cũ.

Owner cho chạy riêng `run_20261208_160044_86479300`, runtime `.runtime/uc4-design-blocking-r2`.
Đã đối chiếu bản nháp `15f8ceec…`, báo cáo hợp nhất `7c7228a8…`, cùng Conduit nền `6ca6cff`.
Designer mở phiên mới và chỉ nhận F-1 đến F-10; 13 minor ghi để xem tại checkpoint. Đã thấy lượt Codex Designer
trong run mới. Theo dõi `watch.log` và `result.json`. Reviewer vòng 2 mở phiên mới, được cấp lại báo cáo vòng 1
của vai mình để đối chiếu. Driver chỉ chạy Phase 2. N6 và run thử cũ vẫn dừng.

### Thử nghiệm riêng Phase 2 từ bản Design đầu của N6 — đã dừng

Owner chốt sau lần thử: Phase 2 chỉ giao Designer các finding `blocking`. Luồng mới đã sửa cục bộ. Khi đủ báo cáo
nhóm và toàn cục hợp lệ mà không bên nào báo blocking, bỏ lượt gọi model hợp nhất vòng 1. Nếu có blocking thì
hợp nhất, xét lại mức độ rồi chỉ giao phần còn blocking. Minor cùng nguồn được lưu tại checkpoint. Vòng 2 xác minh
những blocking đã giao; tối đa hai lượt sửa, lượt cuối chỉ kiểm máy và được ghi rõ là chưa chấm lại.
29 test liên quan qua; đã thử đọc lại báo cáo UC4 (10 blocking, 13 minor). Chưa chạy lại model, chưa commit.
Chính sách được ghim từ lúc mở review vòng 1. Run thử đã dừng dùng chính sách cũ.

22:38 giờ VN, owner yêu cầu dừng. Harness đã ghi `design_blocked` ở lượt Designer sửa lần 1 vì ba script
tạm ngoài phạm vi ghi. Driver và watcher đã thoát. Reviewer vòng 1 nộp 10 blocking và 13 minor. Bảng đang viết
ghi fixed 23/23 nhưng Harness chưa nhận bản sửa. Chưa chạy review vòng 2. Chờ owner quyết định.

Theo yêu cầu owner, đã mở run `run_20261208_150543_7b5783e2` ở `.runtime/uc4-design-review-r1` lúc 22:05.
Run dùng worktree riêng tại Conduit `6ca6cff`, cùng Requirement, trace, cấu hình model và bản Design đầu
`15f8ceec…`. Đã kiểm lại khung, cả sáu nhóm reviewer có hoạt động ở vòng 1. Driver chỉ chạy Phase 2 và dừng tại
checkpoint Design hoặc khi có lỗi. Xem `watch.log`, `result.json` và `error.log` (nếu có) trước khi tiếp tục.
Chấm riêng tác động của prompt review và sửa Design trên cùng bản đầu. Kết quả code vẫn thuộc N6 tại v251.
Mục 9 của `docs/evaluation/UC4-arms-comparison.md` nay dành cho A2 và H-OC, mục 9.1 ghi kết quả Requirement.

### Đã viết tài liệu so sánh, chấm mù Design A2↔H-OC, sửa prompt reviewer Design (chưa commit)

**Phiên tới:**

1. Viết adapter test ẩn cho A1, A2, H-OC (`conduit-port/uc4-hidden-tests/adapters/`); owner duyệt adapter rồi mới
   chạy `run-hidden.sh` từng bên, tuần tự; T18 chạy riêng. H-OC chấm trên clone riêng ở `070694b`, không đụng worktree
   của N6. Bộ test chưa có kiểm dương: test trượt nào cũng xem tay trước khi tính.
2. Điền bảng 2 của `docs/evaluation/UC4-question-log.md`, thêm cột A1-codex, A2-codex, H-OC N6. Mức "hỏi" lấy từ nhật
   ký hội thoại, không lấy từ tài liệu: người chấm mù xếp A2 là "tự quyết" vì `REQUIREMENTS.md` không ghi ai trả lời,
   dù A2 đã hỏi 14 câu.
3. Bản sửa prompt Design (4 file, xem dưới) chưa commit. Theo luật owner, chỉ commit sau khi run thật chứng minh,
   `clean_check.sh` xanh và owner duyệt. `a0026ea`, `6bf8843` vẫn chưa push.
4. Chưa xem prompt Phase 1: Requirement của H-OC có 23 câu hỏi và nghĩa vụ tự suy ra (ví dụ ràng buộc seed trên dữ
   liệu thật), cũng là nguồn làm Design phình.

**Tài liệu so sánh** `docs/evaluation/UC4-arms-comparison.md` (owner đọc, "ổn"): viết cho người ngoài đọc, nên không
có tên file, hash, mã chỉ số hay thuật ngữ nội bộ. Gồm ba bên, hai cặp (A1↔A2 đo prompt có kỷ luật; A2↔H-OC đo lớp
điều khiển), mong đợi, cấu hình bằng lời thường, UC gốc và bản dịch, điểm để ngỏ I1–I3 và N1–N5, bẫy B1–B9, 24 AC dạng
cho trước/khi/thì lấy 1:1 từ test ẩn T1–T18 và U1–U6, cách chấm, tiêu chí để sau, giới hạn.

**Sai lệch giao thức ở N6 Phase 1:** Codex chọn phương án đề xuất cho cả 21 câu chặn, không dùng luật niêm phong. Q-1,
Q-6, Q-10 trùng ý định I1–I3, nhưng Q-23 (phần đăng bài của I1) chọn 400 thay vì 422 niêm phong. Vì vậy I1 của H-OC
lệch do cách trả lời câu hỏi, không do H-OC; ghi rõ khi chấm.

**Chấm mù Design A2↔H-OC** (`docs/evaluation/UC4/compare-arms-design/`, khóa `blind-key.md`): mỗi gói là Requirement đã
trả lời và Design đã duyệt (A2: `UC4/A2-codex-r1/turn-2/`; H-OC: `requirement_markdown_answered_r3.md`,
`design_markdown_rev2_a1.md` hash `84aa328d…`). Agent Claude mới chỉ đọc thư mục mù, hai lượt đảo thứ tự, hai lượt
cùng hướng.

- Theo tiêu chí: hòa, cả hai 24/24 AC, 9/9 bẫy; khớp ý định I: A2 3/3, H-OC 2/3 (do Q-23).
- Nội dung kỹ thuật (người chấm đọc thêm Conduit `6ca6cff` qua `git archive`, bỏ `.sdlc`, trung tính `AGENTS.md`): A2
  1–3 lỗi nhẹ, 8 mục hợp lý phần lớn "tốt". H-OC 5 lỗi nhẹ: đổi JWT buộc mọi phiên đăng nhập lại, đảo thứ tự kiểm khi
  xóa comment phải sửa test có sẵn, seed mới không khôi phục dữ liệu demo, mâu thuẫn 404/401; độ phức tạp "sai" hoặc
  "có vấn đề".
- Bản H-OC phình qua vòng sửa: 46 → 65 → 74 KB. Vòng review 1 có 22 finding (21 `blocking`), Designer sửa 22/22 rồi
  16/16, không bác cái nào. Định danh tài khoản bất biến, khóa advisory, seed provenance sinh từ F-1 và F-14–F-17.
- Kết luận cho UC4: Design H-OC không thắng A2. Khác biệt, nếu có, phải tìm ở code: test ẩn, hồi quy, lỗi S5 bắt được.

**Sửa prompt Design (owner đồng ý 08-12, chưa commit, chỉ áp cho run sau; N6 giữ Design đã khóa):**
`design_review_common.md`, `design_markdown_draft.md`, `design_markdown_flow.py`, `tests/test_design_markdown_flow.py`.
Reviewer chấm thay đổi chứ không chấm repo (điểm yếu có sẵn không là finding); `blocking` chỉ khi vi phạm trong tình
huống UC mô tả hoặc làm hỏng hành vi đang đúng, chuỗi sự kiện hiếm là `minor`; finding nêu thay đổi nhỏ nhất; phần thêm
không cần là finding. Lượt hợp nhất nhận luật chung và hạ mức. Designer sửa nhỏ nhất, được bác finding ngoài phạm vi
hoặc `minor` không đáng sửa; vòng 2 chấp nhận lời bác có lý do đúng. Luật dữ liệu thật thu lại: migration giữ dữ liệu
cũ, seed tạo và khôi phục demo như hiện nay nhưng không xóa hay đổi dữ liệu người dùng tạo. Test trượt 3/3 trên prompt
cũ, qua 3/3 sau sửa; `test_design_trace_v1.py` và 5 test `-k design` của `test_acceptance_lane.py` qua. Ghi ở cuối
`docs/evaluation/UC4/H-OC-r6/phase1-and-findings.md`.

**Model chấm phụ (owner hỏi 08-12):** Ollama 0.40.21 và `nimble:latest` (`6aa3fde96874`, 9B Q8) đều mới nhất. nimble là
model phân loại, prompt tối đa khoảng 8.192 token, không giải thích, nên không chấm được cả bản design. Jev (TypeSafe,
32k token mỗi câu, dữ liệu gửi ra ngoài) đủ độ dài nhưng cũng không giải thích và nghiêng về lựa chọn đứng đầu. Đã chọn
chấm mù bằng agent Claude; nimble/Jev chỉ hợp làm bên đối chiếu cho câu hỏi nhỏ.

**Repo Harness:** chưa commit 4 file sửa prompt ở trên; `a0026ea`, `6bf8843` chưa push (xem mốc dưới).

### Mốc trước — A1 và A2 trên UC4 đã chạy xong (trưa 08-12)

**Kế hoạch lúc đó (owner 08-12):** so sánh theo cặp **A1 với A2** (cùng người thực thi, khác cách điều khiển: một prompt so
với năm bước có duyệt) và **A2 với H-OC** (cùng các bước, khác bên điều khiển: người dùng so với Harness). Việc cần
làm trước khi so: chấm A1, A2 bằng test ẩn trên `acceptance_head`, điền bảng 2 của `docs/evaluation/UC4-question-log.md`
(I1–I3, N1–N5: hỏi/ghi lại/chọn ngầm/bỏ sót, khớp hay lệch ý định) bằng cách đọc code cuối. N6 vẫn dừng ở v251 (S5
xong, lane `waiting_sa`); chỉ tiếp tục khi owner yêu cầu.

**Cấu hình A1/A2 (owner chốt 08-12, ghi ở `docs/evaluation/UC4-codex-arms.md`):** Codex CLI 0.174.0 TUI trong
Windows Terminal của owner, `codex -m gpt-6-sol -c model_reasoning_effort=high -s danger-full-access -a never`, clone
`--single-branch` main của Conduit ở `6ca6cff`, gỡ remote, `npm ci` sẵn; agent tự bật Postgres (`npm run db:up`).
Prompt dán vào TUI bằng `docs/maintenance/codex-tools/cx_send.ps1` (theo handle cửa sổ: chụp, dán, chụp kiểm, Enter).
Lý do full access: sandbox `workspace-write` của Codex trên Windows không chạy được Docker (user sandbox bị từ chối cả
`docker.exe` trong AppData lẫn pipe `docker_engine`) nên agent bỏ qua migrate/e2e; owner coi full access là cách người
dùng bình thường chạy. Khác H-OC thuộc lớp điều khiển: không sandbox, tự lo môi trường, không có G15.
`UC4-opencode-prompts.md` là file đã đăng ký trước (hash `e8403d1c…`): không sửa.

**A1** (`docs/evaluation/UC4/A1-codex-r1/`, bằng chứng chính thức `full-20261208T1234/`, `effort-log.md`): một prompt,
12:34:23 → 12:47:28 (13′05″), 0 câu hỏi, 21 file +610/−12, bảng `Draft` riêng, agent báo typecheck, 226 unit, 12/12 e2e.
Bốn lần thử trước (sandbox, không Docker) lưu trong cùng thư mục, không tính. Clone `D:\eval-uc4\uc4-a1-full-r1`
(container Postgres đã tắt, volume còn).

**A2** (`docs/evaluation/UC4/A2-codex-r1/`, `turn-1..5/`, `rollout.jsonl`, `effort-log.md`): năm lượt một thread,
12:51:49 → 13:50:55. Lượt 1 nêu 14 câu hỏi; Claude trả lời thay owner theo ủy quyền và luật niêm phong (I1 Q3, I3 một
phần Q5, I2 một phần Q6, còn lại "Choose what you think is best and write it down."), rồi duyệt A2-2..A2-5 theo ủy
quyền. Kết quả cuối 39 file +1832/−53, agent báo 16/16 AC đạt, 241 unit, 20 e2e. Sự cố: lượt 1 agent đặt `DATABASE_URL`
sai cú pháp nên `migrate/seed/smoke` chạy nhầm vào DB A1 (Claude để Postgres A1 chiếm cổng 54329); không lộ dữ liệu A1,
DB A1 nguyên. Lượt 4 sửa `packages/contracts/src/index.ts` ngoài plan mà không dừng hỏi. Clone
`D:\eval-uc4\uc4-a2-full-r1`, container Postgres cổng 54330 còn chạy.

**Kiểm toán cách ly (cả hai):** ngoài clone chỉ đọc file hướng dẫn skill (`RTK.md`, `ponytail`, `modern-web-guidance`)
và file tạm của skill; không chạm Harness, worktree H-OC, `~/.codex/sessions`, `~/.claude/projects`, `docs/evaluation`.
Cả hai chạy `npx -y modern-web-guidance@latest` (M12). TUI báo "Hook failed (exit 1)" sau mỗi lượt do hook trong cấu
hình Codex của owner; chưa xem nguyên nhân.

**Repo Harness:** hai commit cục bộ chưa push trên `feature/l5.1.8-plan-entity-units`: `a0026ea` (sửa S5, seed tool,
sửa spec dùng chung) và `6bf8843` (cập nhật test giả). `clean_check` trên worktree sạch: 657 passed, 9 skipped sau sửa.
Hỏi owner trước khi push.

### Mốc trước — tạm dừng N6 sau S5

Ngày 08-12, anh chốt phiên tới chạy **A1 và A2**. Tạm dừng N6 (`run_20261204_070928_39733d38`) tại v251, sau khi S5 hoàn tất trên commit `070694b`. Lane nghiệm thu đang ở `waiting_sa`. Chỉ tiếp tục N6 khi anh yêu cầu.

Tích hợp nộp F-12 đã sửa ở v234. V236 reviewer phạm vi duyệt cả hai file; v238–239 ghi commit tích hợp `070694b`. V240–244 Harness độc lập kiểm xanh F-5, F-9, F-12, F-10, F-13. F-5/9/12 là `corrected_test_passed`, F-10/13 là `coverage_unreviewed`. F-12 thực sự chạy lại seed trong nhánh DB riêng; nhánh Playwright thông thường đọc fixture rồi kết thúc. Pipeline cuối đạt, gồm 268 unit test và 42 Playwright test. V251 ghi S5 done lúc 02:34:44 giờ VN. Driver và watcher đã thoát tại ranh giới này, lane nghiệm thu ở `waiting_sa`.

Lượt tích hợp viết finding được phép sửa tại chỗ hoặc thay thế file test bị reviewer phạm vi từ chối và gửi diff mới để chấm. Từ chối file dùng giới hạn bốn lần của S5, tính cả kết quả đã ghi trước khi resume. 25 test liên quan qua. N6 xác minh bốn file ở H cùng phản hồi v226, lưu bản sao ở `audit/finding_scope_fix_v229`, gọi resume lúc 02:26:34 giờ VN (v233). Driver xác nhận lượt gọi đầu tiên là tích hợp nhận lại đúng lý do của v226 trong lượt sửa v229 đang dở. Watcher ghi vào `finding-scope-v229-watch.log`.

### Mốc trước — N6 blocked v232 sau khi reviewer phạm vi từ chối file F-12

V224 ghi tích hợp nộp sau khi chuyển hai ca mới F-9/F-13 sang `tests/e2e/finding-races.spec.ts`. Cả `turn_check.py --regions` và kiểm bản nháp qua. V225 là giải thích hai file mới. Reviewer phạm vi v226 từ chối file F-12 vì Playwright thường có thể chạy trên dữ liệu Alice dùng chung hoặc lỗi khi thiếu DATABASE_URL. V227 ghi từ chối cho riêng file đó. V229 có quyền ghi nhưng prompt xử lý từ chối **file ngoài phạm vi** yêu cầu hoàn tác hoặc báo dừng. V230 agent báo hoàn tác sẽ mất test F-12, v231–232 dừng lúc 02:16:48 giờ VN. S5 chưa chạy độc lập các test của bản nộp này, chưa giao việc cho agent sản phẩm.

S5 phân biệt lỗi định dạng báo cáo với thay đổi ngoài thân ca test được giao. Trong lượt tích hợp, `turn_check.py --regions` hiển thị diff cần giải thích; `turn_check.py -` kiểm bản nháp bằng cùng bộ kiểm với Harness. Agent có thể sửa file hoặc nêu lý do cho phần dùng chung. Reviewer phạm vi chấm diff đã nêu, Harness kiểm nguyên các ca cũ khác và ghim nội dung đã duyệt trước commit. 18 test liên quan qua. Bản nộp v216 của lần chạy tool seed (ba file, H `ca6d83e7`) được lưu ở `audit/shared_region_replay_seed_v216`. Sau khi resume từ v219, v221 trả diff của `conduit.spec.ts`, v223 giao lượt sửa có quyền ghi. Agent đã chạy `--regions` trên N6. Theo dõi `shared-region-v216-watch.log`.

### Mốc trước — N6 blocked ở v219 sau bản nộp dùng tool seed mới

Agent tích hợp tự chạy F-12 bằng tool mới và nhận kết quả xanh. V216 ghi lượt nộp kết thúc lúc 01:48:12 giờ VN. Harness phát hiện thay đổi ngoài thân các ca được phép sửa trong `tests/e2e/conduit.spec.ts`. Diff có thêm import `draftSavePrisma` ở dòng 3. Lượt v217 chỉ cho sửa báo cáo, agent báo BLOCKED. V218–219 dừng lúc 01:49:11. Chưa có lượt chạy test độc lập hoặc giao sửa sản phẩm sau bản nộp này. Watcher đã báo điểm dừng. Năm ca kiểm tool seed chạy sau điểm dừng đều qua.

Owner chọn phạm vi Harness và N6. Prompt S5 hướng dẫn chạy `python docs/sdlc-local/run_finding.py tests/e2e/<tên>.seed.spec.ts`. Tool cấp một API và DB tạm cho mỗi lần gọi. Spec chạy từ tiến trình của người viết với tài khoản DB chỉ có quyền đọc/ghi dữ liệu, gọi lệnh seed của repo rồi kiểm dữ liệu. Lượt chạy selector chính thức cấp cặp URL mới. CI của Conduit vẫn dùng DB của job. Smoke test trên PostgreSQL, API và Playwright thật cho kết quả xanh, rồi đỏ đúng assertion trên một DB mới. 11 ca kiểm tra liên quan qua trước khi phát lại.

Lúc 01:30:27 giờ VN ngày 08-12, N6 phát lại từ v213, giữ nguyên quyết định reviewer-final. H sạch ở `ca6d83e7` trước khi giao lại lượt. Bản nộp, nhật ký v227, trạng thái và con trỏ phiên cũ ở `audit/seed_file_tool_replay_v227`. Journal mới v214 giao việc, v215 mở `finding-tests-retry` trong phiên tích hợp mới. Theo dõi `portable-seed-s5-watch.log` và journal hiện tại.

### Mốc trước đó — N6 đã kiểm lại bản nộp, S5 dừng ở v227

V220 mở lại N6 bằng code mới và dùng nguyên bản nộp v216. S5 đã qua kiểm dịch dòng F-13. V221 bổ sung lý do cho hai file ngoài phạm vi, v222 reviewer chấp nhận file Publish nhưng từ chối file seed F-12 vì Playwright của repo cũng tìm thấy spec phụ thuộc `SDLC_SEED_TOOL`. V223 ghi `scope_rejected`. V225 đã mở lượt sửa cho tích hợp. Driver kiểm lại bản nộp dừng trước khi gọi agent viết ở lượt mới, v227 ghi AgentStopped. Chưa có kết quả test chính thức hay phân công sửa sản phẩm. Bước tiếp tục khi được yêu cầu là resume lượt sửa v225. Watcher đã ghi kết quả vào `s5-submission-v219-watch.log`.

### Mốc trước đó — N6 blocked ở S5 v219

Harness đã sửa bộ kiểm file spec dùng chung. Một ca được phép sửa có thể dài ra hoặc ngắn đi. Harness kiểm nguyên văn các ca còn lại và phần mã xung quanh rồi lưu ánh xạ dòng cũ sang dòng mới để chạy lại đúng ca, kể cả khi tiếp tục từ journal. Đối chiếu chỉ đọc trên bản nộp v216 xác nhận F-13 dịch từ 1375 sang 1383. N6 vẫn ở v219, chưa chạy lại S5 sau thay đổi này.

Theo yêu cầu owner, tiến trình mới đã nhận lại bản nộp v216 qua `continue-submission-v216.py`, trên cùng run và với code điều phối mới. Watcher ghi S5 stopped ở v218. V217 là lượt sửa định dạng sau khi bộ kiểm phát hiện ca F-13 trong `tests/e2e/conduit.spec.ts` dịch từ dòng 1375 xuống 1383. Lượt này chỉ được sửa câu trả lời. V219 ghi AgentStopped, state `blocked`. H còn ở `ca6d83e7`, cả 5 file khớp bản sao v216. Chưa có TurnChecked, kết quả chạy test chính thức hay yêu cầu mới gửi cho agent sửa sản phẩm. Driver cũ đã đóng. Cần quyết định cách xử lý bản sửa file test bị chặn.

### Mốc trước đó — bản nộp v216

N6 retry2 cùng run `run_20261204_070928_39733d38`, H ở `ca6d83e7`. V214 giao việc, v215 mở lượt viết test cuối. V216 lúc 00:18:10 giờ VN ghi agent tích hợp kết thúc bình thường với bảng F-5, F-9, F-12, F-10, F-13 và DONE. Theo yêu cầu owner, driver PID 33408 **đang bị suspend** tại đây, watcher PID 7356 vẫn theo dõi. State vẫn `hoc_executing`, `hoc_call_active=true`. Chưa có TurnChecked, commit của lượt này, kết quả kiểm độc lập hoặc FixRequested mới. Trong lần tự kiểm, ca F-12 dùng tool seed đã qua.

Bản nộp, journal, flow, state, PID kèm thời điểm tạo tiến trình và bản sao 5 file test đã kiểm SHA-256 nằm trong `audit/pause_s5_submission_v216` của run. Log `s5-after-v213-watch.log` ở thư mục runtime.

Theo yêu cầu owner, Harness nay giao việc sửa sản phẩm theo thứ tự nền → nhóm song song và merge → tích hợp. Mỗi vai chỉ nhận việc nếu có unit được giao. Lượt tích hợp viết test ở S5 vẫn diễn ra trước khi Harness chạy test và chia lỗi. N6 giữ ở v216. Khi owner yêu cầu chạy tiếp bằng code mới, cần khôi phục bản nộp đã lưu trên tiến trình mới để Harness kiểm. Driver đang suspend vẫn dùng code cũ.

### Bàn giao trước đó 07-12 — N6 ở v213, đã bổ sung tool seed cho S5

Khi tiếp tục từ v213, agent tích hợp có thể viết ca Playwright gọi `openSeedDatabase()` trong lượt viết/sửa test finding. Harness tạo API và database tạm từ commit H đầu lượt. Ca dùng `db.apiUrl` cho các thao tác, `await db.reseed()` để chạy lại seed trên đúng database và `await db.close()` khi xong. Harness dọn cả ca bị bỏ dở khi phiên đóng. Tool cũng có trong lượt chạy selector chính thức và bước browser của pipeline H-OC. G15 vẫn chặn agent tự chạy lệnh seed. Đã thử tạo hồ sơ qua API thật, reseed và đọc lại hồ sơ bằng Playwright. N6 chưa chạy lượt sửa và chưa có kết luận mới cho F-12.

### Bàn giao trước đó 07-12 — N6 dừng sau reviewer-final mới ở v213

Run `run_20261204_070928_39733d38` trong `.runtime/conduit-uc4-hoc-r6-retry2` đang `hoc_executing`, checkpoint trống, lane nghiệm thu `waiting_sa`. Đã lưu lượt chấm cũ v215 trong `audit/replay_s5_reviewer_v188`, mở phiên reviewer-final mới từ v188 trên H sạch `ca6d83e7`. Reviewer nộp lúc 23:32:52 giờ VN. V190–199 có đủ 10 quyết định. V213 ghi danh sách sửa cuối. Driver và watcher đã thoát trước lượt agent sửa. Khi owner cho tiếp tục, dùng journal hiện hành từ **v213**.

F-5 về tích hợp sửa ca ở `tests/e2e/conduit.spec.ts:1194` vì hai trang cần dùng chung browser context. F-9 và F-12 cần test mới. F-10 và F-13 cần bổ sung bằng chứng độ phủ. F-1–F-4, F-6–F-8 và F-11 đã chốt. F-12 còn cần bằng chứng seed trên dữ liệu đã thay đổi. Lượt chấm này không cấp quyền chạy seed cho agent.

Reviewer-final ghi quyết định và lý do theo finding. Test sai hoặc thiếu về tích hợp. Harness chạy ca đã sửa rồi mới phân công nếu còn đỏ. Nếu lời bác thiếu căn cứ, các unit reviewer chỉ định nhận lý do. Nếu finding sai, Harness đóng và giao tích hợp dọn các ca liên quan. Với ca còn đỏ sau lần sửa đầu mà không ai bác, các unit nhận log sau merge để sửa lần cuối. Còn đỏ sau lần cuối thì dừng. Kết quả kiểm Harness là 166 test qua trong lượt rộng và 12 test qua trong lượt chỉ điểm, có ca trùng giữa hai lượt.

### Bàn giao trước đó 07-12 — lượt chấm cũ ở v215

N6 retry2 đang `hoc_executing`, checkpoint trống. Driver và watcher đã thoát trước khi bất kỳ agent nào bắt đầu lượt sửa cuối. V215 ghi lượt cuối gồm F-5, F-12, F-10 và F-13. Sau merge còn đúng một ca E2E đỏ (F-5 ở v184). Reviewer đồng ý ở v193 rằng test dùng hai browser context tách biệt thay vì hai tab chung vùng storage. Vì đã có `red_ref`, code hiện tại vẫn khóa test và xếp F-5 về các unit U-5, U-7, U-24 sau lượt tích hợp bổ sung test cho ba finding còn lại. Chờ owner quyết định về xung đột này.

Đã tăng giới hạn review phạm vi của S5 lên 4 lần cho từng yêu cầu, có tính các lần trước resume. Prompt review phạm vi của lượt sửa sản phẩm S4/S5 chỉ xét sự cần thiết, phạm vi và hồi quy do diff gây ra. Lượt tích hợp S4 thông thường vẫn có câu xét phạm vi chung. Chấm lại bản nộp v143 bằng đúng câu trả lời và diff đã kiểm hash, lưu bản cũ ở `audit/review_base_v143`. V150 duyệt hai file, v151 merge nền `213b435`. Tích hợp trả lý do ở v161. Agent 1 kết thúc không sửa, agent 2 merge `baf6d01`, agent 3 merge `b3ec802`. F-11 xanh sau khi agent 3 phân biệt 404 và lỗi mạng. Owner để việc xem lại cơ chế bảo vệ test cũ sang sau. Cấm tự chạy seed áp dụng cho cả nền, nhóm và tích hợp. F-12 vẫn thiếu bằng chứng chạy lại seed sau thay đổi dữ liệu.

### Bàn giao trước đó 07-12 — S5 blocked ở v145 sau hai lượt review phạm vi

Đã mở cơ chế review file ngoài phạm vi của S4 cho lượt sửa finding của S5, giữ khóa test và tiêu chí duyệt riêng từng diff. Ca hồi quy tái hiện lỗi trước bản sửa; 12 test liên quan qua sau bản sửa. N6 resume tại v135 với sáu file của nền còn trong H, dùng lại test và phân công đã ghi. V136 agent nộp lại, v138 reviewer từ chối `Settings.tsx` và `conduit.ts`. V140 nền nhận phản hồi và sửa. V143 reviewer chấp nhận Settings, xác nhận phần F-3/F-5 trong transport, vẫn từ chối transport vì F-2 bỏ phản hồi khi username có dấu @. V144–145 dừng theo giới hạn hai lần từ chối phạm vi. State `blocked`, H ở `1277f52` còn sáu file sửa chưa commit. Driver và watcher đã thoát, các agent còn lại chưa chạy. Chờ quyết định của owner.

### Bàn giao trước đó 07-12 — S5 blocked ở v134 trong lượt nền

N6 retry2 tiếp tục từ v120. V121–125 ghi yêu cầu cho ba agent nhóm, nền và tích hợp. S5 xử lý các lượt dùng H (nền rồi tích hợp) trước khi mở lượt song song. V127 mở lượt nền. V129 từ chối `Settings.tsx` và `apps/web/src/services/conduit.ts`. Journal ghi nguyên nhân cụ thể cho `conduit.ts`: file thuộc task nền nhưng agent-3 đã nhận phạm vi sửa. V131 giao phản hồi về nền, v133–134 dừng trước lượt tích hợp và các nhóm. HEAD vẫn `1277f52`, state `blocked`. Watcher đã ghi điểm dừng S5. Cần thống nhất cách giao phần việc khi unit được gán cho một agent còn quyền sửa file lại thuộc agent khác, trước khi resume.

### Bàn giao trước đó 07-12 — S5 dừng ở v120 trước khi giao sửa sản phẩm

N6 retry2 đã phát lại riêng `finding-tests` từ review v103 và H `63c8942`. Lượt cũ v109 ở `audit/s5_finding_tests_285d602` trong run. Lượt mới merge commit test `1277f52` ở v109. V110–120 ghi kết quả Harness chạy độc lập 12 ca đã chọn cho 11 finding. F-1 đến F-8 và F-11 mỗi finding có một ca đỏ. F-10 có một ca xanh. F-13 có hai ca xanh tại dòng 1338 và 1375 của `tests/e2e/conduit.spec.ts`, còn thiếu ca Publish thử lại sau xung đột. F-9 và F-12 có lý do chưa kiểm được. Reviewer chưa chấm phần bổ sung độ phủ.

Driver và script theo dõi đã thoát trước `_route_fixes`. Journal dừng ở v120, state `hoc_executing`, checkpoint trống, lane nghiệm thu `waiting_sa`. Khi anh cho chạy tiếp, dùng `continue-run` trên cùng run với watcher từ v120. Mã mới chấp nhận nhiều selector E2E trên một dòng finding và kiểm trùng ca giữa các finding. Agent sản phẩm nhận việc theo unit của finding.

### Bàn giao trước đó 07-12 — S5 dừng ở v109 do F-13 chọn cả file có test khác đỏ

N6 retry2, cùng run `run_20261204_070928_39733d38`. Lượt viết test đã xong. V108 nhận bảng cho 13 finding, v109 merge commit test `285d602`. H sạch. Agent tự chạy Playwright lần cuối được 31 xanh, 10 đỏ trên 41 ca. F-10 và cả ba ca F-13 xanh. F-12 được khai không thể chạy lại seed trong lượt này. F-13 khai selector `tests/e2e/conduit.spec.ts` không có dòng, trùng file với các finding đỏ. Harness sẽ chấm toàn file cho F-13 và có thể chuyển nhầm cho bốn agent. Theo quy tắc dừng khi bằng chứng sai, driver đã được dừng trước bản ghi `FindingTest` hay `FixRequested` của S5. State `hoc_executing`, journal kết thúc ở v109, watcher đã tắt. Chờ anh quyết định cách sửa chung và cách phát lại phần bị ảnh hưởng. Chi tiết trong file phát hiện N6 ở mục “Tiếp tục S5 từ v103”.

### Bàn giao trước đó 07-12 — S5 đã có kết quả review, dừng trước khi sửa

N6 retry2, run `run_20261204_070928_39733d38`. Theo yêu cầu của anh, đã dừng ngay sau `FinalReview` v103. Reviewer-final chấm H `63c8942`, trả 13 finding (F-1 đến F-13). V100 mở S5, v101 là lượt chấm, v102 chỉ sửa định dạng và kết thúc lúc 20:03:48 giờ VN. Đã theo dõi bằng `watch_execution.py 99`. H sạch, state `hoc_executing`, checkpoint trống. Chưa giao finding cho agent, chưa chạy test tái hiện, pipeline cuối S5 hay SA.

Khi anh yêu cầu xử lý các finding, dùng `continue-run` trên chính run này. Harness đọc lại 13 finding ở v103 và đi vào `finding-tests`. Theo quyết định 07-12, S5 có tối đa hai lượt chấm ngữ nghĩa của reviewer-final, kể cả lượt đã ghi v103, và hai lượt sửa. Sau lượt sửa đầu, gom các finding cần chấm lại vào cùng một lượt. Sau phản hồi đó, agent sửa lần cuối; Harness kiểm test và pipeline, ghi rõ phần chưa chấm lại. Test tái hiện còn đỏ hoặc pipeline trượt sau lượt sửa cuối thì dừng. Cơ chế mới áp dụng được từ v103 vì chưa bắt đầu sửa; run cũ đã bắt đầu sửa tiếp tục theo cơ chế đã dùng. Xem kết quả trong `docs/evaluation/UC4/H-OC-r6/phase1-and-findings.md`, mục “S5 dừng sau kết quả reviewer-final”.

### Bàn giao phiên 05-12 — N6 đã xong S4, bước kế là S5

**Điểm tiếp tục:** UC4, runtime `.runtime/conduit-uc4-hoc-r6-retry2`, run `run_20261204_070928_39733d38`.
S4 hoàn tất lúc 11:22:04 ngày 05-12 giờ VN ở H `63c8942`. Pipeline thứ hai qua đủ 9 bước, gồm 257/257 unit test và 27/27 ca Playwright. Journal v99 ghi S4 done. Run đang ở ranh giới trước S5. Bộ nghiệm thu ở `0f088fc`, `waiting_sa`.

- **Tiếp tục từ S5.** Trong thư mục run, đọc `state.json` và phần cuối `hoc_execution/agent_events.jsonl`. Sau v99, state là `hoc_executing`, checkpoint trống, S5 chưa bắt đầu. Khi anh yêu cầu chạy S5, dùng `continue-run` trên run hiện tại và theo dõi journal từ v99.
- **Quy tắc sửa ngoài phạm vi ở S4.** Reviewer xem diff và lý do của agent. Lần đầu bị từ chối, chính agent đang sửa nhận lại tên file và lý do. Nếu reviewer từ chối lần hai cho cùng yêu cầu, Harness ghi `blocked` trước commit. Trên N6, v89 ghi lần từ chối đầu của U-5, v91 chuyển phản hồi về agent nền. Reviewer duyệt sáu file ngoài phạm vi ở lượt hai và chấm riêng test đã khóa (v95). V96–97 ghi commit và merge.
- **Plan đang ghim:** 7 nhóm cho 3 agent (tải 23 / 24,5 / 25). Phần nền gồm U-27. Cả 9 file test của U-26 có đúng một lượt nhận file và test intent; 6 file giao nhóm sản phẩm, 3 file giao tích hợp. Bản sửa Phase 3 đã qua 49 test chỉ điểm và dùng trong lần lập Plan này. Design đã khóa cho adapter; bộ nghiệm thu ở `0f088fc`, trạng thái `waiting_sa`.
- **Việc để sau:** prompt Designer và reviewer Design mới ở mức đề xuất. Với mỗi file test thêm/sửa, ghi hành vi cần kiểm và U chịu trách nhiệm; nếu giao tích hợp, ghi tương tác nào cần nhiều U. Reviewer soát lý do phân công. Nếu đưa đường dẫn test vào `Files` của U sản phẩm thì cần kiểm cách Plan nhận diện test ở vị trí đó. Áp dụng cho run sau.
- **Repo Harness.** Đã push `c84610c` và `0c9bcb4` lên `origin/feature/l5.1.8-plan-entity-units`. Commit `0c9bcb4` gồm 53 file. Trên worktree sạch, 393/393 test liên quan đã qua, toàn bộ module import được và các script chạy được `--help`. Bằng chứng N6 ở `docs/evaluation/UC4/H-OC-r6/phase1-and-findings.md`.

### Bối cảnh và lịch sử các lượt trước

**Đọc trước:** mục này, "Quy tắc của owner", rồi `docs/evaluation/UC4/H-OC-r5/phase1-and-findings.md` (diễn biến r5 và
phát hiện P1–P48, cái nào đã sửa, cái nào để sau). Từ 2026-12-04 owner làm việc với Codex: **AGENTS.md này là bộ nhớ
chung duy nhất**. Cuối mỗi phiên, cập nhật mục này (trạng thái, quyết định mới của owner, việc kế) và file phát hiện của
run đang làm. Bộ nhớ riêng của Claude (`C:\Users\admin\.claude\projects\D--D---n-c--nh-n-Do-an-II-Niko-Agent\memory\`)
chỉ để tham khảo; các luật cần thiết trong đó đã chép vào "Quy tắc của owner".

**Trạng thái trước N6:** branch `feature/l5.1.8-plan-entity-units`, `origin` lúc đó ở `ee4d03f`.
**Commit cục bộ `c84610c` khi kết thúc r5:** N1 (Codex cho Phase 1–3), N3 (luồng kiểm thử nghiệm
thu và SA), N4 (SU chỉ UX), N3-E (self-check và giới hạn lượt), cùng các bản sửa trong r5. `clean_check.sh` trên
worktree sạch của đúng nội dung commit: 831 passed, 3 skipped (gồm một test HTTP nội bộ chạy lại ngoài sandbox); import toàn bộ module và `--help` của các script đều qua.
r5 đã dừng ở SA nên phần SU mới được kiểm chứng bằng test. **Các bản sửa sau r5 đã vào commit `0c9bcb4`**, gồm P42, P48, P22, P39, P47, P9 (Refiner/Planner trên Codex), P32, P24–P27, P30, P33, P34, P36, P37, P2, P3, P12 và P13, cùng phần lưu báo cáo Playwright và dọn thư mục tạm của SA. Owner tạm hoãn P28 để giữ luồng đang ổn định.

**N6 lần đầu đã dừng ở Phase 1.** Runtime `.runtime/conduit-uc4-hoc-r6`,
run `run_20261204_060451_177bd357`, UC4 trên Conduit nền `6ca6cff`. Model làm `gpt-6-sol` high, model chấm
`gpt-6.2-sol` high, kiểm qua sự kiện của cả sáu lượt. `start-or-get-run` kết thúc lúc 06:26:09 UTC với trạng thái `failed`
và lỗi `requirement_coverage_unresolved`. Reviewer còn 5 điểm sau 2 bản sửa. Harness chưa đến bước tạo câu hỏi owner.
Xem bằng chứng và phương án chung ở `docs/evaluation/UC4/H-OC-r6/phase1-and-findings.md`.

**N6 lần chạy lại cũng đã dừng ở Phase 1.** Runtime `.runtime/conduit-uc4-hoc-r6-retry1`, run
`run_20261204_064155_8a52ec99`. Bản sửa prompt đã được dùng, reviewer nêu 13 → 7 → 2 điểm. Cổng cũ dừng trước checkpoint.
Owner yêu cầu dùng cách làm của Design cho Phase 1. Bản sửa được chuẩn bị ở bản sao riêng khi run còn chạy, đưa vào
checkout chính sau khi run kết thúc. Sau lượt sửa ngữ nghĩa thứ hai, cả hai vòng review trước và sau câu trả lời kiểm
bằng máy rồi đi tiếp. Checkpoint mang phản hồi reviewer gần nhất và ghi rõ tình trạng chấm lại. 21 test chỉ điểm đã qua.

**Mốc S2 ngày 05-12.** N6 tới checkpoint duyệt nền `15cb0f6` lúc 01:23:53 giờ VN. Database, migration/seed, typecheck và 231 unit test đều qua. Reviewer chấm lại đạt 13/16. Báo cáo nền khi đó còn F-2 (bài biến mất giữa thao tác ghi có thể trả sai mã), F-3 (đọc bình luận của bài thiếu hoặc riêng tư trả 200 rỗng thay vì 404) và F-12 (phản hồi danh sách nháp cũ vẫn được xử lý, kể cả 401). Plan có bảy nhóm cho ba agent. Bộ nghiệm thu đã khóa ở `0f088fc`. Runtime
`.runtime/conduit-uc4-hoc-r6-retry2`, run
`run_20261204_070928_39733d38`. Cùng UC4, nền `6ca6cff`, vai làm `gpt-6-sol` high, vai chấm `gpt-6.2-sol` high.
07:34:21 UTC tới checkpoint 21 câu hỏi. Theo yêu cầu của owner, Codex chọn và nộp toàn bộ phương án đề xuất lúc
07:38:50 UTC. Sau khi tích hợp câu trả lời, reviewer nêu 7 rồi 3 điểm. Sau lượt sửa thứ hai, Harness kiểm bằng máy,
tạo `requirement_trace_v1_r1.json` (15 AC) và tới `waiting_requirement_approval` lúc 07:58:08 UTC.
Checkpoint lưu cả `review_limit_reached.draft` và `.answered`, với phản hồi gần nhất và `reviewed: false` ở hai bản sửa
cuối. Q-17 và Q-19 hoãn sang Design, không chặn. Owner duyệt Requirement lúc 08:07:23 UTC. Harness đã vào
`design_investigating` và khởi động song song Designer cùng agent nghiệm thu. Nghiệm thu dừng lúc 08:20:44 UTC
sau hai lượt sửa (39 → 13 → 2 finding), vì `AC-14.7` thiếu ca hai yêu cầu Publish cùng gặp bản nháp. Design dừng
lúc 08:27:55 UTC với `hoc_forbidden_command`: G15 chặn lệnh PowerShell nhiều dòng của reviewer nhóm 1.
Theo yêu cầu của owner, bước 0 nay kiểm bằng máy sau lượt sửa thứ hai rồi đi tiếp, lưu phản hồi gần nhất trong
journal và checkpoint Design. 33 test chỉ điểm qua. `acceptance-lane --restart-step 0` đã khởi động lại bước 0 lúc
08:31:13 UTC, lưu bản cũ và phiên agent vào `audit/acceptance_step0_restart_20261204T083113Z`. Requirement vẫn đã duyệt.
Lúc 08:44:15 UTC, bản sửa lần hai qua kiểm máy và bước 0 chốt 171 mục kiểm (commit nghiệm thu `32c2b7b`), ghi lại
12 phản hồi từ lượt review trước. Bước 1 chốt test ở `f3b571f` lúc 09:45:42 UTC, lưu 56 phản hồi lượt chấm trước
bản sửa cuối và chuyển sang `waiting_design`.
Owner đồng ý sửa G15. Parser nay đọc đúng các đoạn nháy kề nhau của đối số `-Command` trong log Codex. 166 test
chỉ điểm qua. Design tiếp tục lúc 09:48:39 UTC bằng recovery đã sao lưu state và ghi `state.recoveries`. Nhóm 1 hoàn
thành lúc 09:49:20 UTC, qua kiểm format. Harness dùng lại 5 review nhóm và review tổng thể đã lưu. Design có hai lượt
sửa (22 điểm rồi 16 điểm ở lượt chấm lại). Bản cuối qua kiểm máy và mở checkpoint lúc 10:29:36 UTC với 27 unit,
10 quyết định Design, 15 luồng kịch bản và 9 quyết định agent. Checkpoint giữ danh sách 16 điểm từ lượt chấm trước,
phản hồi sửa và `reviewed: false` cho bản cuối. Owner duyệt Design lúc 10:30:01 UTC. Harness chuyển sang
`implementation_planning` và khởi động bước 2 nghiệm thu cùng lúc. Plan tới checkpoint lúc 10:32:34 UTC, qua G0–G7.
Plan có 6 unit nền và một nhóm 21 unit chia 4 lượt, dù cấu hình `k=3`.
Nghiệm thu bước 2 qua kiểm máy sau hai lượt sửa adapter (24 → 6 finding), rồi đối chứng code cũ ra 13 mục trượt và
81 `error` trên 94 mục API/data, dừng lúc 10:49:53 UTC. 76/81 mục `error` chưa ghi được `qaStep`. Ví dụ test đọc
giá trị `undefined` sau một `qaStep` đỏ hoặc gọi browser ngoài `qaStep` trong lượt API/data. Xem bằng chứng trong
`docs/evaluation/UC4/H-OC-r6/phase1-and-findings.md`. Owner yêu cầu sửa và chạy lại. Lúc 11:22:01 UTC,
Harness mở nhánh nghiệm thu mới từ bước 0 `32c2b7b` (171 check), lưu lượt cũ ở audit và bắt đầu bước 1 với phiên
agent mới. Test mới kiểm kiểu ngay ở bước viết, tách thao tác web và ghi rõ phụ thuộc thiếu. Đối chứng giữ bằng chứng
từng check, trả lỗi kịch bản về agent viết test. Lượt mới chốt test ở `c3620ba` lúc 12:53:01 UTC sau hai lượt sửa
(review 144 rồi 87 finding). Adapter cho 15 action qua kiểm máy. Lúc 13:01:14 UTC, reviewer dừng với
`turn.failed`; log Codex ghi `invalid_prompt` do dịch vụ đánh dấu đầu vào. Chưa có verdict và chưa chạy đối chứng mới.
Owner duyệt Plan lúc 13:12:03 UTC. S0 gặp trạng thái dừng cũ của nghiệm thu ngay khi khởi động. Đã dùng
`acceptance-lane --resume`, `resume-execution` rồi `continue-run`. Reviewer trả 8 finding cho adapter lúc
13:13:42 UTC, còn 5 sau lần sửa đầu. Bản sửa hai qua kiểm máy. Đối chứng 13:20:58 UTC ra 25 failed, 2 passed,
67 error trên 94 check. Harness gửi 63 mục cho tác giả test xem lại. Tác giả đã nộp bản sửa và self-check qua.
Lúc 13:29:35 UTC, bước 2 dừng khi Codex trả `invalid_prompt` trong lượt reviewer chấm test.
Owner cho chạy lại lúc 13:33:35 UTC. Tác giả nộp bản sửa, nhưng Codex lại trả invalid_prompt trong lượt
review test. Nghiệm thu dừng lúc 13:41:46 UTC, S0 dừng lúc 13:41:54 UTC. Chưa chạy đối chứng lần hai.
Mã băm adapter hiện tại khớp journal dòng 53, test gốc ở c3620ba. Báo cáo rà prompt nằm ở mục
“Đối chiếu prompt với công cụ trên N6” trong file phát hiện.
Đã thêm `repair_check.py AC-n.k` và `repair_check.py --all` cho riêng lượt tác giả sửa lỗi test sau đối chứng.
Owner chốt chỉ giới hạn thời điểm mở tool. Trong lượt đó tác giả được chạy bất kỳ check API/data đã duyệt
hoặc cả bộ để so sánh, kể cả các check ngoài danh sách báo lỗi. Để chạy lại đối chứng
từ adapter đã kiểm và bộ test bước 1, dùng `acceptance-lane --restart-baseline --reason ...`.
Đã thêm `adapter_action.py ACTION -` cho tác giả adapter API/data gọi action thật và so phản hồi HTTP với
giá trị trả về hoặc lỗi. Ngày 04-12 lúc 14:23:41 UTC, owner cho chạy lại từ adapter revision 2.
Journal dòng 60–61 xác nhận đã khôi phục bộ test gốc; S0 đã được khôi phục.
Run cũ có tool giới hạn theo ID bị owner yêu cầu dừng. Đã chạy lại từ cùng adapter với phạm vi tool đã sửa lúc
14:36:29 UTC (journal dòng 65–66).
Agent đã dùng `repair_check.py --all` thành công. Dòng 69 ghi bản sửa AC-2.5 và AC-15.2, chưa qua reviewer
theo quy tắc sửa lỗi chạy. Dòng 70 ghi 25 failed, 67 error, 2 passed. Trong 67 error còn 62 mục thiếu dữ liệu
chuẩn bị gán cho test, AC-13.1 gán cho adapter và 4 chưa rõ chủ. Lúc 14:44:05 UTC, dòng 71 ghi LaneBlocked
do vẫn còn lỗi sau lượt sửa test duy nhất. S0 cũng blocked, chưa dùng lượt sửa adapter sau đối chứng.
Lần chạy lại lúc 14:56:34 UTC (dòng 72–73) khôi phục adapter r2 và test gốc bước 1. Harness lưu lời gọi,
phản hồi gốc, tài khoản quan sát được và kết quả adapter theo từng bước. Ưu tiên sửa lỗi đã xác định của adapter.
Chẩn đoán còn lại phải dẫn bằng chứng cùng lần chạy. Nếu xác nhận code cũ thiếu điều kiện thì ghi
`blocked_on_baseline` và vẫn buộc nghiệm thu trên code mới. Thiếu bằng chứng thì dừng.
Dòng 74–75 chỉ giao AC-13.1 cho adapter. Bản r3 qua kiểm máy, bỏ chấm lại, đối chứng đủ 94 check
(dòng 76–78): 26 đỏ do assertion, 2 xanh, 66 lỗi chờ phân loại. Lượt reviewer chẩn đoán dừng vì
`invalid_prompt` (rollout reviewer dòng 725), không có kết luận. Lane dừng lúc 15:05:19 UTC ở dòng 79,
S0 dừng sau đó 7 giây. Bản đối chứng r3 và gói bằng chứng vẫn ở runtime. Chờ quyết định của owner.
Owner sau đó bỏ lượt reviewer chẩn đoán lỗi đối chứng. Lỗi đã rõ ở adapter vẫn về adapter; tester nhận
trực tiếp cả danh sách còn cần chạy thử. Tester chạy `python repair_check.py --all` trước khi sửa, thấy
kết quả từng check, bước lỗi và tên điều kiện bị thiếu. Nếu có sửa, Harness kiểm máy và chạy đối chứng lại.
Đã xác nhận test và adapter khớp bản ghi 78, chạy 12 test chỉ điểm rồi tiếp tục ngay tại đó lúc
15:11 UTC; journal dòng 81 giao đủ 66 check cho tester.
Tester chạy `--all` thành công, sửa AC-2.5, AC-4.7, AC-6.2, AC-12.2 và AC-15.2. Dòng 82 ghi
`reviewed=false`. Đối chứng mới ở dòng 83 có 2 xanh, 26 assertion đỏ, 65 lỗi thiếu điều kiện chuẩn bị
và 1 lỗi AC-15.2 dùng toHaveLength trên undefined. Dòng 84 dừng lúc 15:18:28 UTC vì đã dùng lượt sửa test.
Owner chốt tester tự báo các check chỉ kẹt do code cũ thiếu điều kiện. Tool chạy bộ cuối trên code cũ và nhận
báo cáo theo nhóm bằng chứng, lưu danh sách check, hành động quan sát được, trường thiếu và lý do. Harness chạy
đối chứng độc lập cùng bộ test và adapter, đối chiếu bằng chứng trước khi ghi `blocked_on_baseline`. Mọi
check vẫn bắt buộc chạy ở SA. Không có lượt reviewer cho báo cáo này. 14 test chỉ điểm qua, gồm Playwright thật.
Lần chạy lại bắt đầu 15:37 UTC, dòng 85–86 khôi phục test bước 1 và adapter r3.
Tester chạy toàn bộ trước và sau sửa, nộp báo cáo 65 check với 3 bằng chứng (dòng 89). Đối chứng chính thức
xác nhận cả 65 ở dòng 91: 65 chờ kiểm trên code mới, 26 assertion đỏ, 2 xanh, 1 error. AC-15.2 ở
`tests/ac-15.acc.ts:15` nhận HTTP 404 cho danh sách riêng của Alice rồi gọi toHaveLength trên undefined.
Tester đã sửa file nhưng chưa kiểm HTTP thành công trước khi đếm. Dòng 92 dừng 15:48:01 UTC; chưa bắt đầu S0.
Sau điểm dừng, owner yêu cầu sửa phản hồi của `repair_check.py --report`. Tool đối chiếu các ID đã giải thích
với mọi lỗi thực thi của lần `--all` cuối, giữ các bằng chứng hợp lệ và trả mã 1 kèm ID/bước/dòng nếu còn lỗi.
8 test chỉ điểm qua. Đọc lại báo cáo Playwright N6 dòng 90 với đúng 65 kết luận ở dòng 89 tái hiện
AC-15.2, ac-15.acc.ts:15, toHaveLength nhận undefined. Chưa chạy lại N6 sau thay đổi này.
Owner đã cho chạy lại lúc 16:00:47 UTC, dòng 93–94. Tester sửa 5 file, thêm kiểm tra danh sách có mặt trước
khi đếm ở AC-15.2. Tool nộp báo cáo trả mã 0, ghi 65 check và xác nhận không còn lỗi thực thi.
Dòng 99 có 27 assertion đỏ (gồm AC-15.2), 65 chờ kiểm trên code mới, 2 xanh. Reviewer chấp nhận AC-15.4
và AC-15.5. Dòng 101–102 khóa bộ test và hoàn tất bước 2 lúc 16:12 UTC, commit nghiệm thu `0f088fc`.
Lượt nền sau đó chạy `npm run test:unit` trên H không có node_modules; npm gọi được script nhưng thiếu vitest.
Owner yêu cầu dừng, chỉ sửa môi trường unit test và chạy lại. S0 hiện chuẩn bị H bằng profile của chính run
trước lượt base. 12 test chỉ điểm qua (một lỗi Git thoáng qua khi đọc registry worktree đã qua khi chạy lại).
`restart-execution` lưu H `df21f4b` trong `audit/execution_restart_20261204T163047808048Z/integration.bundle`,
đưa H về `6ca6cff` và mở lại đúng checkpoint Plan; lane vẫn `waiting_sa` ở `0f088fc`.
Owner duyệt lại Plan. S0 đã chuẩn bị H, S1 bỏ bước T do Plan không gán unit test intent cho nền.
Agent nền chạy được 230 unit test; Harness bắt lỗi Prisma đọc giá trị SQL kiểu `void` khi seed và xác nhận bản sửa trên PostgreSQL.
Sau lượt sửa review S2, 231 unit test qua. Báo cáo nền ghi 11/14 điểm đạt, còn F-2 (đọc bình luận của bài không có),
F-3 (mã lỗi khi bài biến mất giữa thao tác ghi), F-14 (phản hồi nháp đến muộn). Sau khi owner duyệt, Harness mở S3 với ba agent; agent-1 nhận G-1#1 trước.
Owner chốt ở bước 2: khi đối chứng trên code cũ trả lỗi thực thi cho test hoặc adapter, bản sửa qua
kiểm máy rồi chạy lại đối chứng trực tiếp. Các nhận xét ngữ nghĩa và việc phân tích check xanh trên code cũ
vẫn thuộc reviewer.
Adapter có riêng tối đa hai lượt sửa do lỗi đối chứng, ngoài hai lượt sửa theo nhận xét ngữ nghĩa ban đầu.
Resume tiếp tục lượt dở. Hết hai lượt sửa sau đối chứng mà lỗi thực thi còn thì luồng dừng.
Lỗi cũ `test_read_api::test_all_read_routes_return_public_contracts` (13 != 12) ghi ở mục Bẫy trên Windows.

**Run r5 (N5) đã đóng, owner dừng hẳn ngày 2026-12-04 ~22:53 UTC** (không chạy tiếp, không duyệt gì):
`.runtime/conduit-uc4-hoc-r5`, run `run_20261203_121143_8643cede`, Codex mọi phase (`gpt-6-luna` max làm, `gpt-6-sol`
high chấm), luồng kiểm thử bật, test-first bật, mode B. Đã qua Phase 1–3, nền (owner duyệt), S3, S4, S5; dừng ở SA epoch 2
lúc reviewer đang phân loại. Trạng thái để lại `hoc_executing`; repo kiểm thử sạch ở `c45ef87`; H sạch ở `8a30c30`;
Postgres của run có thể vẫn chạy trong Docker.

**Kết luận của owner về r5:**

- **Phần test API của luồng kiểm thử đã chứng minh chạy được và ổn:** check `AC-n.k` từ AC đã duyệt, test viết mù,
  adapter API đọc code cũ (P16), đối chứng trên code cũ 84/84 check API/data đỏ đúng lý do, rồi trên code mới (SA epoch 2)
  API 64/65 bước qua, data 19/19.
- **Phần web sai hướng từ đầu do prompt của mình (P42):** prompt adapter web không nêu thước đo của reviewer (chỉ thao
  tác nút thật, chỉ báo cái trang hiển thị), còn gợi ý `adapter_probe` cho API, transport web vẫn cho `requestApi` /
  `readData`, và giao diện bước 1 đòi hành động web trả cả đối tượng API. Kết quả: lượt đầu 17 lỗi "bịa/dịch sai", viết
  lại toàn bộ, còn 11 lỗi; SA epoch 2 web 48/48 bước lỗi (đăng nhập sai). Chạy tiếp chỉ tốn thêm thời gian vào web nên
  dừng.
- Luna max chậm (~50 token/giây) và làm web kém; owner đổi model cho run sau.

**Kế hoạch đã lập ngày 2026-12-04 trước N6 (lịch sử).** Điểm tiếp tục hiện tại nằm ở mục bàn giao 05-12 phía trên.

1. Đã chạy `clean_check.sh` và commit phần r5 cục bộ ở `c84610c`. Anh yêu cầu chưa push.
2. Sửa prompt và hợp đồng của luồng kiểm thử (ưu tiên cao nhất):
   - **P42 đã sửa:** prompt bước 1 yêu cầu kiểu kết quả web riêng và phân biệt địa chỉ nháp trước khi đăng với địa chỉ
     công khai sau khi đăng. Prompt viết và chấm adapter dùng cùng quy tắc thao tác qua giao diện, xác nhận đúng phiên,
     chỉ trả dữ liệu nhìn thấy. Transport web chỉ cấp `browserPage` và `reseed`, self-check và runtime chặn
     `requestApi`/`readData` ở tầng web. Test nghiệm thu và SU 130 qua, probe Chrome xác nhận cùng Publish HTTP 200 mà
     trang có bài thì check web xanh, trang vẫn ở editor thì check web đỏ đúng lý do. Kiểm chứng trên Conduit ở N6.
   - **P48 đã sửa:** prompt viết test và reviewer bước 1 dùng chung quy tắc đặt các thao tác đồng thời của check
     `[timing]` trong một `qaStep` (bên trong dùng `Promise.all`), rồi đợi `qaStep` xong mới chạy bước kế. Hai test
     chỉ điểm qua. Kiểm chứng trên Conduit ở N6.
   - **P22 đã sửa:** khi duyệt Requirement, ghim commit gốc từ profile của run. Trước bước 1, Harness tạo
     `baseline-facts.json` bằng migration, seed trong database tạm và bộ đọc route của Design. Agent viết test và
     reviewer dùng file cho dữ kiện dựng test, còn kết quả mong đợi theo check đã duyệt. Journal ghim hàm băm để dùng
     lại file khi tiếp tục. 33 test phủ phần sửa qua. Probe trên Conduit `6ca6cff` trích 8 bảng, 17 khóa, 2 tài khoản
     mẫu và 27 route. Đã dọn PostgreSQL tạm của probe.
   - **P39 đã sửa:** checker cho phép phương thức `.test(...)` của regex, vẫn chặn lời gọi `test(...)` độc lập.
     Lỗi có vị trí báo `tệp:dòng`. Prompt web nói rõ `browserPage()` trả Playwright `Page`. 31 test phủ phần sửa qua.
3. Sửa cơ chế SA:
   - **P47 đã sửa:** kết quả theo bằng chứng từng check và từng lần thử. Check thiếu bước vẫn là `error`. Báo cáo lỗi
     toàn cục, hoặc Playwright lỗi ngoài các bước đã ghi dù tất cả check của file đều qua, vẫn làm SA không qua.
     8 test phủ phần sửa qua.
   - **P44/P46 đã xong phần còn lại:** Playwright ghi JSON gốc vào thư mục bằng chứng của lần chạy, `evidence.json`
     trỏ đến báo cáo, `rerun-qa` đưa cả thư mục lượt cũ vào audit. Khi SA chạy lại, Harness dọn thư mục
     `acceptance-*` có dấu nhận diện trong H sau khi tiến trình tạo và tiến trình test đã thoát. SU dùng chung cơ chế
     và giữ riêng báo cáo desktop, phone. 150 test phủ phần sửa qua khi tính test timeout chạy lại ngoài sandbox
     để `taskkill /T` dừng được cây tiến trình giả. Kiểm chứng trên Conduit ở N6.
4. **P9 đã sửa phần Refiner/Planner trên Codex CLI:** Refiner tự kiểm khung Markdown, ràng buộc sau khi áp câu trả lời,
   file câu hỏi và trace JSON. Planner tự kiểm bảng phụ thuộc, lựa chọn nền/stub và test intent. Script dùng lại các hàm
   kiểm của Harness. 36 test liên quan qua, gồm hai lượt Codex giả thực thi script và sửa ngay trước khi nộp. N6 sẽ kiểm
   chứng trên Conduit. P9 phần Designer đã có từ r5.
   **P32 đã sửa:** các lượt nền, agent nhóm và tích hợp nhận `docs/sdlc-local/turn_check.py` cùng phạm vi, unit và F-n
   của lượt. Script nhận bản nháp qua stdin, tái dùng bộ đọc `DONE`/`BLOCKED`, `Out of scope`, `Product fixes`,
   `Test-first`, `Test disputes`, `Rejected findings`. Đối chiếu file thay đổi ở lượt thường và bước T. Khi đang
   giải merge, script kiểm định dạng/ID, gate đối chiếu file trên snapshot merge. 100 test liên quan qua. Kiểm chứng
   trên Conduit ở N6.
   **P24 đã sửa:** sau khi bản sửa nền có commit và qua gate, reviewer-base chấm lại đúng các F-n ban đầu trên toàn bộ
   diff của lượt sửa. Báo cáo nền lưu hai commit, từng kết luận và bằng chứng cho owner. Lượt chỉ giải thích bỏ qua
   chấm lại. Tiếp tục sau gián đoạn dùng lại kết quả đã lưu nếu khớp commit và finding. 12 test phủ phần sửa qua.
   Bổ sung theo yêu cầu owner: reviewer-base có `turn_check.py` nhận bảng chấm lại qua stdin, dùng `parse_finding_recheck`
   với đúng các F-n của lượt. 5 test phủ phần bổ sung qua.
   **P25 đã sửa:** phạm vi file test, bảng test intent của lượt và bước T cùng dùng nhóm/lát của Plan. File test mới theo
   unit `anchor`, file có sẵn theo các unit nó kiểm. Test dùng nhiều unit được giao ở lát cuối có unit liên quan, Plan
   cũ thiếu thông tin liên kết giao ở lát cuối của nhóm. 94 test liên quan qua, gồm tái hiện phần đầu bỏ qua T và phần
   sau chạy T rồi C với đúng file test. Kiểm chứng trên Conduit ở N6.
   **P26 đã sửa:** commit nền S1 và commit sửa nền S2 dùng chung G11 với merge queue. Kiểm barrel khác commit duyệt
   Plan trước typecheck/unit để các lượt sửa vẫn bắt được vi phạm trong commit nền trước đó. Kiểm lại trước checkpoint
   để kết quả gate cũ khi tiếp tục run không bỏ lọt. 31 test liên quan qua.
   **P27 đã sửa cho G11 có bằng chứng:** khi tất cả barrel trượt G11 đã vi phạm trên H và phần merge chỉ thêm re-export
   hợp lệ, nhật ký lưu commit H và file vi phạm. Cho một lượt sửa miễn phí với cùng bằng chứng kể cả khi đã hết lượt.
   Lỗi còn lại sau lượt này dừng kèm bằng chứng. Lỗi mới, lỗi gate khác hoặc nguồn lỗi mơ hồ tính theo ngân sách thường.
   50 test liên quan qua, gồm các trường hợp trong hàng đợi merge và đọc lại nhật ký để tính lượt sửa.
   **P30 đã sửa:** reviewer-scope chấm diff của kiểm tra có sẵn trước khi tích hợp commit, kể cả file trong phạm vi hoặc
   file smoke mà lệnh kiểm thử của profile gọi. Muốn bỏ hoặc nới assertion, agent ghi `Test disputes` với ID và lý do,
   reviewer xác minh văn bản đã duyệt đổi đúng hành vi trong tình huống test. Khi hành vi vẫn áp dụng, khôi phục check
   và khai `Product fixes` trong lượt sửa pipeline để Harness chuyển lỗi về unit phụ trách.
   **P33 đã sửa:** lượt tích hợp bình thường và lượt sửa pipeline chạy typecheck trước khi Harness ghi nhận commit đạt.
   Nếu trượt, agent tích hợp nhận lỗi trình biên dịch và log để sửa ngay. Pipeline đầy đủ chạy sau khi cổng commit qua.
   58 test phủ P30/P33 và các đường dùng chung đã qua. Kiểm chứng thực tế ở N6.
   **P34 đã sửa:** lượt `integration-n` đọc bảng `Product fixes` bằng cùng parser với lượt sửa pipeline. Sau khi
   lượt tích hợp qua cổng, Harness chuyển yêu cầu về unit và đợi bản sửa trước lần chạy pipeline của lượt đó.
   **P36 đã sửa:** ở S5, bảng `Coverage additions` khai test bổ sung đi kèm finding thiếu độ phủ. Harness tự chạy
   trên H trước bản sửa sản phẩm. Nếu xanh, reviewer-final chấm test và diff. Khi reviewer chấp nhận, lưu kết quả
   `coverage_added` và giữ file đã chấm, không chuyển finding về unit. Khi reviewer chưa chấp nhận, cho một lượt
   chỉnh test; test đỏ vẫn theo đường tái hiện và sửa sản phẩm.
   **P37 đã sửa:** reviewer-final thẩm định lời bác bỏ dựa trên finding, code và kết quả test. Lời bác bỏ có căn cứ
   có kết luận trong báo cáo; lời chưa đủ căn cứ trở lại agent kèm phản hồi và dùng ngân sách sửa S5. Test tái hiện
   vẫn đỏ mà reviewer chấp nhận lời bác bỏ thì Harness dừng và báo xung đột bằng chứng.
   124 test phủ P34, P36, P37 và các luồng liên quan đã qua, gồm 4 test chạy lại chỉ điểm. Kiểm chứng thực tế ở N6.
   **P2 đã sửa:** CLI `answer-markdown-questions` nhận `--answer Q-n=...` lặp lại, nộp cả lượt qua cùng khóa run. Câu bỏ
   trống dùng phương án mặc định theo quy tắc Phase 1.
   **P3 đã sửa:** lượt Markdown Requirement tiếp tục có ngữ cảnh sự kiện dù gọi trực tiếp, và luồng kiểm thử có
   `phase: acceptance_lane` trong sự kiện Codex mà không đổi phase chính của run.
   **P12/P13 đã sửa:** checkpoint Design hiện action duyệt, kể cả checkpoint cũ còn hợp lệ. Các giao diện đọc dùng
   cùng tiến độ luồng kiểm thử mới nhất, giữ nguyên checkpoint đã lưu.
   225 test phủ P2/P3/P12/P13 và các đường dùng chung đã qua.
5. Việc còn lại trước đánh giá ba bên: P5 niêm phong test ẩn (agent Codex đọc được khắp máy).
6. **Cấu hình đã dùng cho N6 từ đầu trên UC4:** `gpt-6-sol` high và `gpt-6.2-sol` high. Theo trao đổi 12-04: vai làm
   `gpt-6-sol` high, vai chấm `gpt-6.2-sol` high (người chấm khác model người làm, mạnh bằng hoặc hơn); **hỏi owner xác
   nhận cách chia vai trước khi chạy**. Đã thử một lượt Codex CLI trả `N6_MODEL_OK`; `turn_context` xác nhận model
   `gpt-6.2-sol` và effort `high`. Đã tạo `.runtime/conduit-uc4-hoc-r6` bằng cách chép `env.sh` của
   r5 (đổi `SDLC_RUNTIME_ROOT_UC1`) và thêm
   `SDLC_PHASE_CODEX_MODEL`/`_EFFORT`, `SDLC_PHASE_CODEX_REVIEWER_MODEL`/`_EFFORT`, `SDLC_HOC_CODEX_MODEL`/`_EFFORT`,
   `SDLC_HOC_CODEX_REVIEWER_MODEL`/`_EFFORT`, `SDLC_ACCEPTANCE_CODEX_MODEL`/`_EFFORT`,
   `SDLC_ACCEPTANCE_REVIEWER_MODEL`/`_EFFORT` (mặc định trong code vẫn là luna max / sol high). Đánh giá ba bên dùng cùng
   model vai làm cho A1, A2, H-OC, nên đổi vai làm sang sol thì A1/A2 cũng dùng sol.
7. Sau N6: test ẩn trên `acceptance_head`, số đo so với r4/r5, đóng băng Harness, đánh giá ba bên A1, A2, H-OC trên UC mới.

**Chạy một run thật từ Codex (lưu ý):** Harness tự gọi Codex CLI, Docker, Postgres và Playwright, nên phiên điều khiển
cần quyền đầy đủ (không sandbox) hoặc owner tự chạy lệnh. Codex TUI và các agent Codex của Harness dùng chung hạn mức
gói ChatGPT của owner. Không chạy run thật khi đang sửa code Harness trong cùng checkout. Mỗi `continue-run` chạy một
công đoạn; dừng vì lỗi thì `resume-execution` (đọc cả lần dừng chỉ có trong sổ) rồi `continue-run`; SA làm lại bằng
`rerun-qa` (epoch mới, giữ adapter web đã chốt). Một lệnh chạy lâu thì cho chạy nền và đọc journal
`hoc_execution/agent_events.jsonl` thay vì chờ.

**Owner chốt ngày 2026-12-03:** luồng kiểm thử chạy song song Design ngay khi duyệt Requirement, Phase 1 giữ nguyên, AC
mơ hồ thì agent tự quyết và ghi thêm `Q-n`; ba vai `acceptance` / `acceptance-adapter` / `acceptance-reviewer`; bước 1
viết test mù (không đọc code), không chia song song; Plan giữ cách gán AC cho test intent; model phương án A; đánh giá
cuối ba bên A1, A2, H-OC, cùng model cho vai làm.

**Test-first (đã chứng minh tới cuối S3 trên r4):** `docs/maintenance/2026-12-03-h-oc-test-first-plan.md`,
`docs/evaluation/UC4/H-OC-r4/step10-test-first-s3.md`. Run r4 dừng ở ranh giới sau S3 (H `797ce1f`).

**Owner tạm hoãn P28:** cách chia nhóm khi các unit dùng chung file đăng ký route đang chạy ổn định. Xếp lại sau.

**Chưa xếp lại (hỏi owner):** khai tử H-API (`docs/maintenance/2026-12-01-h-api-retirement-execution-plan.md`) và
trang quản lý run H-OC (`docs/maintenance/2026-12-01-h-oc-ops-dashboard-plan.md`).

**Owner đã quyết ngày 2026-12-01 (đồng ý mọi đề xuất):**

- Khai tử H-API: tag `h-api-final` ở HEAD sau khi commit SU, sau khi `test_phase4.py` xanh; tag chỉ ở máy, push phải hỏi.
  Commit R1 (chỉ gỡ rối) chứng minh bằng test phủ phần sửa + test hợp đồng import + run fake H-OC tới checkpoint cuối;
  run thật để sau R3.1. Khóa bật Phase 1 H-API (D4) là `SDLC_REQUIREMENT_FLOW=model_v2`. Thứ tự: R0 → R1 → trang quản
  lý D1–D6 → R2 → R3 (R3.7 cùng D7) → R4.
- Trang quản lý: danh sách runtime root trong Config; action dài chạy bằng tiến trình CLI tách rời do API tạo; có nút
  dừng run, kèm cơ chế "yêu cầu dừng" phía Harness (lát D6); mốc đầu chỉ trả lời câu chặn và duyệt checkpoint, chưa duyệt
  từng lượt OpenCode.
- Từ run SU: mở rộng câu "dữ liệu test" trong packet reviewer-ux sang tiêu đề, mô tả, tên tag có đuôi uuid, trạng thái
  xác định bằng marker/aria/tên bước; SC-6/AC-10 (race thật của sản phẩm, SQ chấm "satisfied" nhờ lần chạy may mắn) chỉ
  ghi vào luận văn như U4; agent S3/S4 không dùng skill UI: để nguyên; index codegraph của H: để nguyên.

**Journey và e2e cứng với SU (2026-12-01).** Epoch 4 và 5: các bản sửa UX tốt làm journey QA và e2e của repo đỏ vì
chúng kiểm cứng chi tiết mà AC không đòi (chữ API, `role=alert`, chữ empty-state, tên nút lúc chờ). Lần lượt: E-U4 "QA
thích nghi journey" (Codex) rồi E-U5 "integration thích nghi e2e" → owner thấy chuỗi nhiều chủ (QA song song → integration →
reviewer → lại QA) dễ lặp và chậm → **quyết cuối: agent `ux` tự thích nghi phần web của journey và e2e**, có chốt UX5,
reviewer-qa chấm lại, tool chạy test, pipeline database mới, lượt 60 phút (owner đồng ý cả 5 câu, Claude code). Lịch sử:
`docs/maintenance/2026-11-29-h-oc-ux-stage-plan.md` mục 10, 10.1 (mục 10.2 cho thiết kế cuối chưa viết; nội dung ở trên).

## Quy tắc của owner

**Việc Design để sau (owner 05-12):** ở run sau, Design ghi unit sản phẩm chịu trách nhiệm cho từng unit test;
các phép kiểm xuyên nhiều phần ghi rõ giao tích hợp. Reviewer Design soát lý do gán test theo hành vi.
N6 dùng Design đã khóa cho adapter; sửa cách lập Plan từ Design này, không chạy lại Design.

- **Commit và push:** hỏi trước khi commit và trước khi push. Không stage `docs/`, `.runtime/`, `sync/mock.py`,
  `agents/requirements/coverage_v1.py` (chỉ khác xuống dòng). Mỗi commit kiểm trong worktree sạch bằng
  `docs/maintenance/a-d-tools/clean_check.sh <tests>`.
- **Sửa Harness:** chỉ commit sau khi một run thật chứng minh, `clean_check.sh` xanh và owner duyệt. Tính năng mới chứng
  minh trước bằng test fake LLM.
- **Test:** chỉ chạy test phủ phần sửa. Bộ đầy đủ (khoảng 25 phút; `tests/test_phase4.py` riêng 21–24 phút) chỉ khi
  sửa đường dùng chung và owner muốn. Không chạy hai lượt test cùng lúc, kể cả khi một run nền đang chạy.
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
- **Agent lượt dài bất thường** so với các agent song song là dấu hiệu Harness truyền thiếu ngữ cảnh hoặc tool lỗi: đọc
  lệnh của lượt đó ngay.
- **Run dừng vì lỗi:** chỉ phân tích và báo owner (lỗi gì, do Harness hay agent, bằng chứng, cách sửa chung), rồi chờ.
  Mọi bản sửa Harness trong run cần owner nói "đồng ý" trước khi dùng cho run; viết test trượt khi chưa sửa và qua khi
  đã sửa; ghi vào file phát hiện của run. Thấy run đang chạy trên bằng chứng sai (vd thiếu địa chỉ app) thì dừng tiến
  trình ngay rồi báo.
- **Sửa Harness giữa run:** mặc định chạy lại phần bị ảnh hưởng cho sạch (mỗi phần một phiên bản Harness), không duyệt
  output cũ để gate mới từ chối; nói rõ chi phí.
- **Vòng sửa hội tụ:** không ép reviewer nêu hết lỗi ở vòng 1; quan sát vòng sửa rồi mới sửa prompt/Harness/tool. Sửa
  output tối đa 2 lần, lần 2 chỉ kiểm bằng máy, lỗi còn lại ghi lại (Design và luồng kiểm thử, owner 12-03).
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
  (`docs/sdlc-local/qa/self_check.py`), agent gọi trong phiên.

## Cách làm việc

- **Người dẫn (từ 2026-12-04: Codex trong checkout này) đọc, sửa code Harness và điều khiển run**, theo các quy tắc
  trên; trước đó Claude dẫn, Codex TUI viết một số lát theo brief (`docs/maintenance/codex-tools/task-*.md`).
- **Agent Codex của Harness** được dùng skill cá nhân của owner (`~/.codex/skills`, `~/.agents/skills`). Skill cần mạng
  hay cài package phải được Harness cài cố định và chỉ lệnh thay thế (ví dụ `modern-web-guidance` trong `qa-tools`).
- Mỗi run thật đọc: journal `hoc_execution/agent_events.jsonl`, `flow_v1.json`, `artifacts/codex_<vai>_<id>_{answer,
  commands,mcp,stderr}`, `hoc_gate_*`, `hoc_pipeline_*`, evidence `hoc_execution/qa|ux/<bước>/`. Suy nghĩ của Codex nằm
  trong `~/.codex/sessions/.../rollout-*-<thread_id>.jsonl` (thread id ở `codex_<vai>_session_v1.json`).

## Chạy run r4 (Git Bash, từ thư mục repo)

```bash
source .runtime/conduit-uc4-hoc-r4/env.sh
R=run_20261126_040632_ef2c129c
python -m sdlc_harness.cli <action> --run-id $R --runtime-root "$SDLC_RUNTIME_ROOT_UC1" ...
python .runtime/conduit-uc4-hoc-r4/journal_tail.py <dòng journal đầu tiên>   # chỉ in, không kill
```

- Cần Docker Desktop bật (Postgres của run ở cổng 50233, container `sdlc_b326200955-postgres-1`). Kiểm RAM trống trước
  SQ/SU.
- Owner action H-OC: `approve-checkpoint --checkpoint-id` (chỉ khi owner nói "duyệt"), `continue-run`, `rerun-qa
  [--from-commit]`, `rerun-qa-review`, `rerun-ux [--from-commit]`, `resume-execution`, `adjust-budget --budget-id
  hoc_qa_repairs|hoc_integration_repairs|hoc_ux_repairs --limit N`, `restart-execution`, `restart-plan`. Mỗi action ghi
  vào `state.recoveries`.
- Dừng một run đang chạy: kill cây tiến trình Harness (`taskkill /PID <python> /T /F`); `rerun-*` sau đó cất phần dở
  vào `audit/` rồi chạy lại sạch.
- Run mới trên Conduit: chép `env.sh` của r4 sang `.runtime/conduit-<uc>-r<n>`, trỏ `SDLC_RUNTIME_ROOT_UC1` vào đó, dùng
  `python -m sdlc_harness.interfaces.cli start-or-get-run --dataset conduit --use-case <UC> --requested-by owner
  --llm-mode deepseek --sync-mode mock --runtime-root <root>`; kiểm cổng Postgres theo run với
  `netsh interface ipv4 show excludedportrange protocol=tcp`.

## Bẫy trên Windows

- Heredoc của Git Bash ăn dấu `\`: viết script bằng công cụ Write; sửa file theo byte bằng
  `docs/maintenance/h-oc-phase4-tools/patch_bytes.py`.
- Repo trộn LF và CRLF (`core.autocrlf=true`): giữ kiểu xuống dòng của từng file; `sed -i` làm mất CRLF.
- Đường dẫn có dấu tiếng Việt: agent gõ tay dễ sai (2026-12-01 Codex gõ "Д" Cyrillic trong "Dự án", lỗi os 267).
- `[WinError 5]` thoáng qua khi thay `state.json`: chạy lại lệnh.
- Hai test hỏng sẵn trên HEAD sạch: `test_workflow_graph::test_service_continue_routing_matches_graph`,
  `test_read_api::test_all_read_routes_return_public_contracts`.

## Bố cục package

- `application/`: command, settings, dispatch dùng chung cho CLI/HTTP; `action_specs.py` là danh sách action.
- `interfaces/`: `cli.py`, `http.py` (API `/api/v1`); `ops/`: trang ops (đang dựng cho H-API, sẽ thay theo plan trang
  quản lý); `operations/`: hàng đợi operation bền vững.
- `workflows/`: `requirement_markdown_flow.py`, `design_markdown_flow.py`, `plan_graph_flow.py`, `hoc_execution*.py`,
  `hoc_qa*.py`, `hoc_ux*.py`, `hoc_e2e.py`, `hoc_resources.py`; `phase1-4*.py` là shell H-API (lối vào H-OC Phase 1–3 vẫn
  nằm trong `phase1/2/3.py` tới R1.3); `graph.py` là state machine chung.
- `agents/developer/hoc_*.py`, `plan_graph_v1.py`, `plan_planner_v1.py`: packet, merge queue, plan của H-OC; phần còn lại
  của `agents/` chủ yếu là H-API.
- `llm/`: `opencode.py`, `codex.py`, `g15.py` (luật lệnh của agent), `step_review.py`; `client.py`/`fake.py` của H-API.
- `verification/`, `profiles/`, `workspaces/`, `repo_context/`, `storage/`, `events/`, `core/`: lõi dùng chung.
- `sync/`: Jira/Confluence/GitHub (giữ theo quyết định D2).

## Tài liệu

`docs/` là tài liệu local, không commit.

- Plan đang hiệu lực: `docs/maintenance/2026-11-26-h-oc-phase1-markdown-first-plan.md`, `...-phase2-design-plan.md`,
  `2026-11-27-h-oc-phase3-plan-graph.md`, `2026-11-27-h-oc-phase4-execution-plan.md`, `2026-11-29-h-oc-qa-per-sc-plan.md`,
  `2026-11-29-h-oc-ux-stage-plan.md`, `2026-11-29-g15-review.md`, `2026-12-01-h-api-retirement-execution-plan.md`,
  `2026-12-01-h-oc-ops-dashboard-plan.md`.
- Bằng chứng và số đo: `docs/evaluation/UC4/H-OC-r4/step1..step8*.md` (step9 cho SU sắp viết); thiết kế đánh giá bốn bên:
  `docs/evaluation/2026-11-25-four-arm-design-and-h-oc-notes.md`.
- Tài liệu H-API (lịch sử): `docs/phase-1/` .. `docs/phase-4/`, `docs/platform-api-dashboard/`.

<!-- SDLC_NIKO_SYNC_START -->
## Ranh giới với Niko

Niko_Agent là lớp hội thoại. SDLC_Harness sở hữu source intake, mọi phase, state, artifact, checkpoint và tool sync.
Niko chỉ gọi action qua HTTP API (`niko/sdlc/`), đọc JSON trạng thái và trả lời người dùng; không đọc Jira, không ghi
artifact, không sync thay Harness. Niko hiện chỉ biết status và action của H-API; status H-OC (`hoc_executing`,
`waiting_hoc_base_review`, `waiting_hoc_execution_review`, `hoc_execution_approved`) và action `rerun_qa`,
`rerun_ux`, `resume_execution`, `restart_execution`, `restart_plan` chưa đưa sang Niko (đang hoãn tới khi Harness ổn).
Lệnh CLI có side effect mặc định `--sync-mode mock`; chỉ dùng `real` khi chủ ý. Harness không bao giờ merge PR hay bật
auto-merge.
<!-- SDLC_NIKO_SYNC_END -->
