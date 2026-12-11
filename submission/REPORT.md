# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Lê Hải Bắc · MSSV: 2A202603710 · Máy đo (CPU, số lõi, OS, Python): AMD Ryzen 7 5700U (8 lõi / 16 luồng), RAM 15,4 GB, Windows 11 Pro 10.0.26300, Python 3.12.10

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`.

## Phần A: SLI, SLO và baseline

Baseline (`results/baseline.json`): shop 8 req/s trong 15 s, không có lỗi bơm vào.

| requests | success_rate | good_rate | TTFT p50 / p95 / p99 | TPOT p50 / p95 | meets_slo |
|---|---|---|---|---|---|
| 137 | 1.0 | 1.0 | 140 / 172 / 266 ms | 8.58 / 9.06 ms | true |

SLO giữ nguyên (`submission/slo.json`): `ttft_p95_ms` = 800, `availability` = 0.99, cửa sổ 30 ngày.

**A1.** SLI đã chọn và lý do tách TTFT/TPOT:

Ba SLI, đo tại gateway cho từng request:
- **Khả dụng (availability):** tỉ lệ request trả 200. SLO 99% trong 30 ngày.
- **TTFT (time to first token):** thời gian từ lúc gateway nhận request đến token đầu tiên được stream. SLO p95 ≤ 800 ms.
- **Good rate:** request vừa 200 vừa có TTFT ≤ 800 ms (định nghĩa trong `lab.py`, dòng tính `good`). Đây là SLI gộp mà các phần sau dùng để tính goodput.
- **TPOT (time per output token):** chỉ theo dõi, không đặt SLO.

Lý do tách TTFT và TPOT thay vì một con số "latency": với dịch vụ streaming, tổng thời gian ≈ TTFT + (số token ra − 1) × TPOT. Ở baseline, TTFT p50 là 140 ms còn TPOT p50 là 8,58 ms. Với 32 token, tổng ≈ 140 + 31 × 8,58 ≈ 406 ms, khoảng 2/3 trong đó là thời gian decode, tỉ lệ thuận với độ dài câu trả lời. Một SLO trên tổng latency sẽ báo "chậm" chỉ vì câu trả lời dài, dù người dùng đã thấy chữ hiện ra ngay. Hai chỉ số còn do hai cơ chế khác nhau quyết định:
- TTFT phản ánh mọi thứ trước token đầu: xếp hàng chờ decode slot, retry và backoff, chuyển fallback, prefill. Đây là phần gateway kiểm soát được, và là thứ người dùng CSKH cảm nhận là "agent có phản hồi không".
- TPOT phản ánh tốc độ decode của model và phần cứng, gần như không đổi theo tải (p50 / p95 = 8,58 / 9,06 ms trong `results/baseline.json`), và gateway không cải thiện được.
Tách ra thì khi TTFT tăng mà TPOT giữ nguyên, ta biết ngay vấn đề nằm ở hàng đợi hoặc retry chứ không phải ở model.

**A2.** p95 TTFT tự tính và so với `results/baseline.json`:

Tôi đọc `results/baseline.requests.jsonl` (137 request, 137 request thành công), sắp xếp `ttft_ms` của các request 200 và lấy phần tử thứ `int(0,95 × n)` theo phương pháp nearest-rank, cùng cách với hàm `pct()` trong `vlab/gateway.py`. Kết quả p50 / p95 / p99 = 140 / 172 / 266 ms (p95 là phần tử chỉ số 130 trên 137), khớp với `results/baseline.json` (140 / 172 / 266 ms). Good rate tự tính = 1,0, khớp `good_rate` = 1.0. Lưu ý: nếu dùng nội suy tuyến tính (ví dụ `statistics.quantiles`), p95 có thể lệch vài ms vì n = 137 nhỏ. Vì vậy cần ghi rõ phương pháp tính percentile khi so sánh.

**A3.** Error budget 30 ngày (phút, số request lỗi ở 300 req/phút):

- Theo thời gian: 30 × 24 × 60 = 43 200 phút. Budget = (1 − 0,99) × 43 200 = **432 phút** (~7,2 giờ), tức trung bình ~14,4 phút mỗi ngày.
- Theo request: ở 300 req/phút, 30 ngày có 300 × 43 200 = 12 960 000 request. Budget = 1% × 12 960 000 = **129 600 request lỗi**. Hai cách khớp nhau: sập hoàn toàn 432 phút × 300 req/phút = 129 600 request.
- Ý nghĩa vận hành: một sự cố lỗi 100% kéo dài 1 giờ tiêu 60/432 ≈ 13,9% budget tháng. Đây là nền cho ngưỡng burn rate ở phần E.

## Phần B: Resilience dưới chaos

**B1.** Bảng trước/sau theo từng hook:

| Thay đổi | errors: success / p95 / amp | outage: success / p95 / amp | ratelimit: success / p95 / amp |
|---|---|---|---|
| starter (`results/before/chaos.json`) | 0.7681 / 172 ms / 1.0 | 0.0 / – / 1.0 | 0.8519 / 172 ms / 1.0 |
| + `is_retryable` (502/503/504), `max_attempts` = 2, chưa chờ (`results/b1-retry/chaos.json`) | 0.913 / 172 ms / 1.188 | 0.0 / – / 2.0 | 0.8519 / 219 ms / 1.0 |
| + `backoff_delay` full jitter, base 50 ms, cap 250 ms (`results/b2-backoff/chaos.json`) | 0.942 / 235 ms / 1.232 | 0.0 / – / 2.0 | 0.8519 / 172 ms / 1.0 |
| + `CircuitBreaker` ngưỡng 5, reset 2 s (`results/b3-breaker/chaos.json`) | 0.942 / 235 ms / 1.232 | 0.0 / – / 0.203 | 0.8519 / 188 ms / 1.0 |
| + `fallback_model` = `fallback-small` (`results/b4-fallback/chaos.json`) | 1.0 / 250 ms / 1.29 | 1.0 / 172 ms / 1.203 | 0.8519 / 172 ms / 1.111 |
| + breaker bỏ qua kết quả muộn khi open, `backoff_delay` chờ đủ `retry-after` (`results/b1-breaker-fix/chaos.json`) | 1.0 / 235 ms / 1.29 | 1.0 / 172 ms / 1.203 | 0.8395 / 188 ms / 1.074 |
| **bản nộp cuối**, thêm token bucket + shedding phần C (`results/chaos.json`) | 1.0 / 234 ms / 1.29 | 1.0 / 172 ms / 1.203 | 0.8519 / 187 ms / 1.123 |

Mỗi dòng là một lần `py lab.py chaos --policy <bản ở bước đó> --out results/<bước>`; dòng sau cộng thêm hook so với dòng trước.

Ghi chú thiết kế:

- Ngân sách cho retry: SLO 800 ms − p95 baseline 172 ms (`results/baseline.json`) ≈ 630 ms. Tôi tính tròn ~600 ms để chừa biên.
- Backoff: full jitter `U(0, min(cap, base·2^attempt))`, base 50 ms, cap 250 ms.
- Breaker:
  - Ở outage, nếu breaker không bao giờ mở thì mỗi request gọi `main-large` 2 lần rồi gọi fallback, tức khoảng 3 lần gọi.
  - Khi breaker mở, request bỏ qua `main-large`. Lần chạy cuối đo được amp 1.203 (`results/b4-fallback/chaos.json`).
  - Chỉ cho đúng một probe ở half-open: dùng `threading.Lock` và cờ `probe_in_flight`.
  - Ngưỡng 5: với 20% lỗi độc lập, xác suất 5 lỗi liên tiếp là 0,2⁵ = 0,00032. Trong khoảng 90 lần gọi, xác suất breaker mở nhầm vào khoảng 2%.
  - Ảnh hưởng của 429 lên breaker ở `ratelimit`: Gateway chỉ ghi nhận thành công khi status == 200, do đó policy không phân biệt được bản chất của lỗi 429 và 503 khi đánh giá kết quả request: cả hai đều được tính là thất bại. Tuy nhiên, `is_retryable` vẫn phân biệt status để quyết định có retry hay không.

    Khi breaker mở do các lỗi 429, request được chuyển sang fallback-small. Nhưng giới hạn ITPM được tính theo key, nên fallback vẫn chịu cùng giới hạn quota và không giải quyết được nguyên nhân gây throttling. Dữ liệu `results/b1-breaker-fix/chaos-ratelimit.requests.jsonl` ghi nhận 6 dòng provider_429 và 7 dòng breaker_open, tất cả đều trả status 429; `fallback_share` gần như bằng 0.

    Vì vậy, breaker mở trong trường hợp này không mang lại lợi ích đáng kể. Nó chỉ chuyển hướng request sang fallback nhưng không tránh được giới hạn ITPM. Tệ hơn, breaker được tạo theo *model* và dùng chung cho mọi tenant, còn ITPM tính theo *key*. Một tenant cạn quota có thể làm breaker `main-large` mở, và tenant khác dù còn quota cũng bị đẩy sang fallback. Đây là khác biệt quan trọng giữa lỗi 503 (provider outage) và 429 (quota/rate limit): breaker hữu ích với outage nhưng không nhất thiết hữu ích với throttling theo key.
- Fallback: `fallback-small` có 12 slot, TTFT gốc 50 ms; `main-large` có 6 slot, 120 ms. `fallback_share` ở outage là 1.0 (`results/b4-fallback/chaos.json`).
- Nhận xét theo từng bước (vì sao success errors ở b1 thấp hơn 0,96, vì sao amp outage ở b3 < 1, vì sao p95 errors tăng): 
  - **b1, retry.** Success của errors tăng từ 0,7681 lên 0,913 nhưng vẫn thấp hơn kỳ vọng 0,96. Với 69 request và xác suất lỗi 4%, số lỗi kỳ vọng là 69 × 0,04 = 2,76. Độ lệch chuẩn của số lỗi theo phân phối nhị thức là σ = √(69 × 0,04 × 0,96) ≈ 1,63. Thực nghiệm ghi nhận 6 request thất bại, cao hơn kỳ vọng khoảng 1,99 độ lệch chuẩn. Đây là dao động có thể xảy ra với mẫu nhỏ, chưa đủ để kết luận retry hoạt động sai. Ngoài ra, một số request đã retry đủ 2 lần nhưng vẫn thất bại do cả lần gọi lại cũng gặp lỗi.
  - **b3, circuit breaker.** Amp ở outage giảm xuống 0,203, thấp hơn 1 vì breaker từ chối phần lớn request ngay tại gateway khi đang mở, không cần gọi provider. Theo `results/b3-breaker/chaos-outage.requests.jsonl`, chỉ 7 request gọi provider. Đó là các request đến trước khi breaker mở và các probe ở half-open. Mỗi request gọi 2 lần, vì retry trong cùng một model không hỏi lại breaker, nên tổng là 14 lần gọi = 14/69 ≈ 0,203. 62 request còn lại bị từ chối ngay với `attempts` = 0. Điều này giúp hạn chế lượng request tiếp tục đổ vào provider đang outage.
  - **p95 errors tăng:** P95 tăng từ 172 ms lên 235 ms sau khi thêm backoff và lên 250 ms khi có fallback. Nguyên nhân là request phải chờ backoff trước khi retry, với thời gian chờ có thể lên tới 100 ms ở lần retry đầu tiên, sau đó còn phát sinh độ trễ của lần gọi lại hoặc fallback. Đây là đánh đổi giữa khả năng phục hồi và thời gian phản hồi.

**B2.** Status được retry và lý do:

- Retry 502, 503, 504.
- Không retry 400/401.
- Không retry 429.
- Lý do và tác hại khi retry 400/401: 400 và 401 là lỗi xuất phát từ request hoặc thông tin xác thực của client. Nếu gửi lại cùng một request không thay đổi nội dung hoặc credentials, kết quả thường vẫn là lỗi cũ. Retry trong trường hợp này chỉ làm tăng provider_calls và amplification mà không cải thiện success rate.

Một vấn đề nghiêm trọng hơn là gateway ghi nhận thành công dựa trên điều kiện status == 200. Vì vậy, mỗi lần retry một request lỗi 400/401 đều tiếp tục được tính là một lần thất bại của model. Một client gửi request sai định dạng liên tục có thể khiến số lỗi tích lũy đạt ngưỡng mở Circuit Breaker, mặc dù provider thực tế vẫn hoạt động bình thường. Khi đó, các request hợp lệ từ tenant khác cũng có thể bị ảnh hưởng.

Do đó, chỉ retry các lỗi tạm thời có khả năng phục hồi như 502, 503 và 504; không retry 400/401 để tránh lãng phí tài nguyên và hạn chế việc lỗi từ client ảnh hưởng đến toàn hệ thống.

**B3.** Đánh đổi `retry-after` với TTFT ở `ratelimit`:

| Lựa chọn ở `ratelimit` | success | good | p95 TTFT | amp | 429 | Tệp |
|---|---|---|---|---|---|---|
| Không retry 429 (b4-fallback) | 0.8519 | 0.8519 | 172 ms | 1.111 | 12 | `results/b4-fallback/chaos.json` |
| Retry 429, chờ đủ `retry-after` | 0.9136 | 0.8148 | 1172 ms | 1.444 | 7 | `results/b3-wait429/chaos.json` |

Lựa chọn và lý giải (vì sao fallback hầu như không cứu được 429, `fallback_share` = 0.0145): Retry 429 và chờ đủ retry-after giúp success tăng từ 0,8519 lên 0,9136 vì một số request được thử lại thành công sau khi quota được giải phóng. Tuy nhiên, good rate lại giảm từ 0,8519 xuống 0,8148 vì thời gian chờ dài làm nhiều request vượt ngưỡng TTFT được xem là đạt yêu cầu. Điều này thể hiện rõ qua p95 tăng từ 172 ms lên 1 172 ms. Good không chỉ đứng yên mà còn *giảm*, vì các lần retry tiêu tiếp quota ITPM của cùng key, đẩy thêm request khác vào 429 và bắt chúng cũng phải chờ. Đếm trong `chaos-ratelimit.requests.jsonl`:

| | thành công | good | thành công ngay lần đầu | thành công nhưng TTFT > 800 ms |
|---|---|---|---|---|
| không retry (`results/b4-fallback`) | 69 | 69 | 68 | 0 |
| chờ `retry-after` (`results/b3-wait429`) | 74 | 66 | 66 | 8 |

Ngoài ra, amplification tăng từ 1,111 lên 1,444, cho thấy việc retry làm tăng số lần gọi provider và tài nguyên tiêu thụ.

Fallback cũng gần như không giải quyết được 429, thể hiện qua fallback_share = 0,0145. Nguyên nhân là giới hạn ITPM được tính theo key, nên chuyển sang fallback-small không đồng nghĩa với việc có một quota độc lập. Nếu key vẫn bị throttling, fallback cũng khó có thể xử lý request thành công.

Vì mục tiêu không chỉ là trả về success mà còn phải đảm bảo thời gian phản hồi, lựa chọn không retry 429 hợp lý hơn trong thí nghiệm này. Phương án này giữ good rate cao hơn, p95 TTFT thấp hơn và amplification nhỏ hơn, dù phải chấp nhận một số request thất bại do rate limit.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Cách chọn `tenant_rate_per_s`, `tenant_burst`:

Capacity của provider: `main-large` có 6 slot (`MODELS` trong `vlab/provider.py`). Một request 32 token giữ slot khoảng 0,12 s × 1,0 (hệ số ngẫu nhiên trung bình 0,7 + 0,6·U) + 31 × 0,008 s = 0,368 s. Vậy thông lượng tối đa ≈ 6 / 0,368 ≈ 16,3 req/s, khớp với dòng "capacity ~15 req/s" mà `lab.py fairness` in ra và với goodput chững ở ~17,0 req/s (`max_goodput_rps` trong `results/ramp_meta.json`, các bậc 16–28 trong `results/ramp.csv`).

- **`tenant_rate_per_s = 10`.**
  - Cận dưới: tải bình thường lớn nhất của một tenant là **8 req/s** (baseline: `shop` 8 req/s Poisson). Rate ≤ 8 thì chính `shop` bị 429 oan.
  - Cận trên: khi `noisy` spam, tổng nhận vào là 5 + 10 = 15 req/s, vẫn dưới capacity ~16 req/s, nên `shop` không phải xếp hàng sau `noisy`.
  - Ở bậc 28 req/s của ramp (~9,3 req/s mỗi tenant), rate 10 gần như không cắt. Phần vượt capacity do `max_inflight` xử lý, và goodput ở bậc 28 vẫn là 17,0 req/s so với max 17,0 (`results/ramp.csv`, `results/ramp_meta.json`).
- **`tenant_burst = 12`.** Trong giây đầu, tenant được tối đa 12 + 10 = 22 request. Con số này lớn hơn phân vị 99,99% của Poisson(8) (= 20 request/giây), nên đợt dồn ngắn của tải bình thường không bị chặn. Burst rất lớn (ví dụ 1000 như bản khởi đầu) cho phép `noisy` bắn hàng trăm request ngay giây đầu và chiếm hết 6 slot. Bucket khởi tạo đầy để tenant mới không bị 429 ngay request đầu.
- **Đã sửa từ 8/8 sang 10/12.** Bản đầu tiên tôi chọn rate 8, burst 8, chỉ dựa trên `shop` 5 req/s ở kịch bản fairness. Bản đó đạt fairness (shop good 0,9722, `results/c2/fairness.json`) nhưng làm **baseline thủng SLO**: 17/137 request bị 429 với `reason` = `tenant_rate_limit`, success 0,8759, `meets_slo` = false (`results/c2/baseline.json`, chạy với CONFIG 8/8). Nguyên nhân là rate 8 bằng đúng tải trung bình 8 req/s, nên mỗi đợt dồn Poisson vượt burst 8 đều bị chặn. Với 10/12, baseline đạt 137/137 (`results/baseline.json`).
- **Đánh đổi.** Nới rate cho `noisy` được nhận nhiều hơn (107 so với 87 request thành công), nên p95 của `shop` trong fairness tăng từ 390 ms (`results/c2/fairness.json`) lên 625 ms (`results/fairness.json`). Con số này vẫn dưới 800 ms, và `shop.good_rate` vẫn là 0,9722.
- `TokenBucket` nạp token theo thời gian trôi qua (`now()` = `time.monotonic()`, không nhảy khi giờ hệ thống bị chỉnh), tối đa `burst`. Việc nạp, kiểm tra và trừ token nằm trong cùng một khối `with self.lock` để tránh race check-then-act: hai thread cùng thấy còn 1 token rồi cùng lấy.

**C2.** 503 sớm so với xếp hàng, số `shop`/`noisy` trước và sau:

| | trước (`results/before/fairness.json`) | sau (`results/fairness.json`) |
|---|---|---|
| shop `good_rate` / p95 TTFT | 0,1111 / 9969 ms | 0,9722 / 625 ms |
| noisy `good_rate` | 0,0623 | 0,3508 |
| noisy `status_codes` | 200: 272, 429: 28 (`provider_429`, ITPM của provider), 504: 5 | 200: 107, 429: 194 (`tenant_rate_limit`, bucket của gateway), 503: 4 (`shed`) |

Cơ chế: bản khởi đầu nhận mọi request. Với 35 req/s đổ vào 6 slot (~16 req/s), hàng đợi trước slot tăng không giới hạn. Mọi request, kể cả của `shop`, chờ đến gần timeout (p95 ~10 s), nên dù "thành công" vẫn vượt SLO 800 ms, và good_rate của cả hai tenant sụp. Theo Little, một request đến khi đã có n request phía trước phải chờ khoảng (n − 5)/6 × 0,368 s + 0,12 s TTFT. Đặt ≤ 0,8 s thì được n ≤ 16. Tôi chọn `max_inflight = 14` để chừa biên, vì `inflight` đếm cả request đang ngủ backoff hoặc đang gọi fallback. Request vượt ngưỡng nhận 503 ngay, tốn vài ms và không chiếm slot, nên request đã được nhận vẫn kịp SLO. Từ chối nhanh một phần còn tốt hơn để tất cả cùng trễ. Kết quả là shop good tăng từ 0,1111 lên 0,9722, và noisy good cũng tăng từ 0,0623 lên 0,3508 (`results/fairness.json`), vì phần được nhận của noisy được phục vụ kịp SLO thay vì kẹt trong hàng đợi.

`should_shed` chỉ dựa vào `inflight`, không dựa vào `recent_p95_ttft_ms`. p95 chỉ cập nhật khi có request thành công. Nếu shed toàn bộ vì p95 cao thì không còn mẫu mới, p95 đứng yên và gateway kẹt shed mãi. `inflight` tự giảm khi request xong nên không có vòng lặp này.

**C3.** Token bucket khi có nhiều replica và bản production:

- Bucket hiện nằm trong bộ nhớ của một process. Với N replica gateway sau load balancer, mỗi replica có bucket riêng, nên tenant thực tế được N × rate. Bản production cần trạng thái bucket dùng chung, ví dụ Redis với một script Lua thực hiện nạp, kiểm tra và trừ một cách nguyên tử (cùng lý do với lock ở C1, nhưng ở mức phân tán), kèm TTL cho key của tenant không hoạt động.
- Giới hạn theo token thay vì theo request: provider tính ITPM theo input token (60 000 token/phút/key, khoảng 72 token/request theo `results/baseline.requests.jsonl`, tức ≈ 13,9 req/s mỗi key). Một request prompt dài tốn gấp nhiều lần request ngắn, nên bucket đếm request vẫn để tenant gửi prompt dài làm cạn ITPM chung. Bucket production nên trừ theo số token ước lượng của request (và điều chỉnh lại theo `usage` thực tế sau khi xong).
- Thêm: rate và burst riêng theo gói/tenant (ví dụ `bank` được ưu tiên hơn `batch`), shed theo độ ưu tiên thay vì theo thứ tự đến, trả header `retry-after` cho client khi 429/503, và đưa số lần từ chối theo tenant lên metric để cảnh báo.

## Phần D: Capacity, đầu gối, Little's law

Ramp open-loop, 3 tenant, mỗi bậc 6 s. Mỗi ô ghi `goodput_rps` / `good_rate` / p95 TTFT (ms). Nguồn: `results/before/ramp.csv` và `results/ramp.csv`.

| offered (req/s) | trước (starter) | sau (policy hiện tại) |
|---|---|---|
| 4 | 3,5 / 1,0 / 157 | 3,5 / 1,0 / 172 |
| 8 | 6,33 / 1,0 / 172 | 6,33 / 1,0 / 203 |
| 12 | 11,83 / 1,0 / 390 | 11,83 / 1,0 / 421 |
| 16 | 16,83 / 0,9619 / 781 | 16,83 / 0,9619 / 609 |
| 20 | 7,17 / 0,3707 / 1594 | 16,83 / 0,8707 / 656 |
| 24 | 7,83 / 0,3241 / 3125 | 16,67 / 0,6897 / 687 |
| 28 | 3,17 / 0,1073 / 5140 | 17,0 / 0,5763 / 687 |

Hai chỉ số tổng hợp (`results/before/ramp_meta.json`, `results/ramp_meta.json`):

| | trước | sau |
|---|---|---|
| `first_step_below_slo_rps` | 16 | 16 |
| `max_goodput_rps` | 16,83 | 17,0 |

**D1.** Đầu gối trước và sau, goodput theo offered:

Đầu gối lấy theo `first_step_below_slo_rps`, tức bậc đầu tiên có `good_rate` < 0,99. Cả trước lẫn sau đều là **16 req/s** (`results/before/ramp_meta.json`, `results/ramp_meta.json`). Vị trí đầu gối gần như không đổi vì nó do 6 decode slot của `main-large` quyết định, và policy không tạo thêm slot.

Khác biệt nằm ở phía sau đầu gối (bảng trên):

- **Trước:** goodput sụp từ 16,83 req/s ở bậc 16 xuống 3,17 req/s ở bậc 28, p95 TTFT lên 5140 ms. Gateway nhận hết, nên hàng đợi trước slot phình ra và mọi request đều trễ quá 800 ms, kể cả request đến sớm.
- **Sau:** goodput giữ 16,67–17,0 req/s đến hết bậc 28, bằng 100% `max_goodput_rps` (17,0), p95 TTFT là 687 ms. Mỗi tenant ở bậc 28 chỉ gửi ~9,3 req/s, dưới rate 10 của bucket, nên chính `max_inflight` = 14 trả 503 ngay cho phần dư. Nhờ vậy request đã được nhận vẫn kịp SLO.

Hệ quả: `good_rate` vẫn giảm sau đầu gối (0,5763 ở bậc 28), vì request bị từ chối được tính là không good. Nhưng goodput nằm phẳng thay vì sụp. Đó đúng là mục tiêu "giữ goodput qua đầu gối".

**D2.** Kiểm Little's law:

- **Lý thuyết.** Một request giữ slot khoảng 0,12 + 31 × 0,008 = 0,368 s. Với S = 6 slot, thông lượng tối đa ≈ 6 / 0,368 ≈ 16,3 req/s.
- **Đo được.** `max_goodput_rps` là 17,0 (`results/ramp_meta.json`), cao hơn lý thuyết một chút. Nguyên nhân là `goodput_rps` = số request good ÷ 6 s, trong đó chỉ đếm request *đến* trong 6 s. Những request còn trong gateway lúc bậc kết thúc (tối đa 14, do `max_inflight`) vẫn chạy xong sau mốc 6 s và vẫn được tính, nên cộng thêm tối đa khoảng 14 / 6 ≈ 2 req/s ở bậc quá tải. Ngoài ra hệ số TTFT ngẫu nhiên (0,7–1,3) làm thời gian phục vụ trung bình dao động.
- **Kiểm chiều L = λ·W** trên `results/fairness.requests.jsonl`, chỉ lấy status 200: 142 request trong 10 s nên λ = 14,2 req/s; W = trung bình `total_ms` = 0,486 s; suy ra **L = λ·W ≈ 6,9** request đồng thời.
  - So với 6 slot: L ≈ 6,9 > 6, tức cả 6 slot luôn bận và trung bình có thêm ~0,9 request đang chờ. W = 0,486 s dài hơn thời gian phục vụ 0,368 s khoảng 118 ms. Phần dư này gồm thời gian chờ slot, retry/backoff và thời gian đi qua gateway. λ = 14,2 req/s gần với capacity lý thuyết 16,3 req/s.
  - So với `max_inflight` = 14: L ≈ 6,9 còn cách xa ngưỡng, nên shedding chỉ bật khi có đợt dồn. Lần chạy này có 5 request bị shed (4 `noisy`, 1 `shop`, `reason` = `shed`, `results/fairness.requests.jsonl`). Hệ thống chạy sát capacity với hàng đợi ngắn, nên request được nhận vẫn kịp SLO (`shop` p95 625 ms).
  - Để so sánh, với CONFIG cũ 8/8 (`results/c2/fairness.requests.jsonl`): λ = 12,2 req/s, W = 0,438 s, L ≈ 5,35. Rate cao hơn cho nhiều request vào hơn, nên L và W cùng tăng, đúng như định luật Little.

**D3.** Số replica cho 60 req/s và giả định:

- **Mức tối thiểu theo Little.** L = 60 × 0,486 ≈ 29 request đồng thời (W đo ở D2). Chia cho 6 slot mỗi replica được ≈ 4,9 replica. Đây là mức tối thiểu khi chạy 100% tải.
- **Provider.** Không nên chạy 100%: để p95 TTFT còn biên và chịu được dao động Poisson, mỗi replica `main-large` nên chạy khoảng 70–75%, tức khoảng 12 req/s (bảng D1: bậc 12 có p95 421 ms, bậc 16 đã chạm đầu gối). Vậy cần 60 / 12 = 5 replica, cộng 1 dự phòng N+1 (một replica sập như kịch bản `outage`, hoặc đang deploy), tổng cộng **6 replica provider**.
- **Gateway.** Gateway chủ yếu chờ I/O nên không phải nút cổ chai. Số replica gateway chọn theo khả dụng: tối thiểu 2, nên là 3 để còn N+1 khi một replica đang deploy. Khi có nhiều replica cần điều chỉnh ba thứ:
  - `max_inflight` là giới hạn *mỗi replica*, phải chia lại theo tổng slot phía sau, ví dụ (36 slot + biên) chia cho số gateway.
  - Token bucket phải dùng chung qua Redis. Nếu không, mỗi tenant được N × rate (xem C3).
  - `tenant_rate_per_s` = 10 được chọn cho capacity khoảng 16 req/s, nên phải nâng theo capacity mới.
- **ITPM.** 60 req/s × 72 token × 60 = 259 200 input token/phút, trong khi một key chỉ được 60 000. Cần xin quota cao hơn hoặc dùng ít nhất 5 key, nếu không provider sẽ trả 429 trước khi slot đầy.
- **Giả định.** Request giống baseline (72 token vào, 32 token ra, `results/baseline.requests.jsonl`); không có chaos; load balancer chia đều tải; `fallback-small` chỉ dùng để dự phòng, không tính vào capacity; TPOT không đổi theo tải (đúng với mock).

## Phần E: Cảnh báo, runbook, postmortem

Luật trong `submission/alerts.json`:

| Rule | severity | cửa sổ dài / ngắn | burn_rate |
|---|---|---|---|
| page-fast | page | 60 / 5 phút | 14,4 |
| page-slow | page | 360 / 30 phút | 6 |
| ticket | ticket | 4320 / 360 phút | 1 |

Phát lại 30 ngày bằng `py lab.py burn`. Trước là rule khởi đầu `error-rate-5m` (page, 5/5 phút, burn 1) trong `results/before/alerts.json`; sau là bộ luật trên, trong `results/alerts.json`.

| Sự cố | Cần | `budget_consumed` | Trước | Sau |
|---|---|---|---|---|
| fast_burn (25% lỗi, 60 phút) | page | 0,0466 | page sau 0 phút | page sau 34 phút |
| slow_burn (8%, 360 phút) | page | 0,024 | page sau 0 phút | page sau 273 phút |
| blip (30%, 3 phút) | không gì | 0,0029 | page (sai) | không bắn |
| chronic (2%, 3 ngày) | ticket, không page | 0,1913 | page sau 4 phút, không ticket (sai) | ticket sau 2200 phút, không page |
| `noise_pages` | 0 | – | 5 | 0 |

**E1.** Ngưỡng và % budget mỗi rule:

Budget 30 ngày = 1% × 43 200 phút. % budget tiêu trong cửa sổ dài = burn × cửa sổ ÷ 43 200.

| Rule | Ngưỡng | Cửa sổ dài / ngắn | % budget trong cửa sổ dài | Hết budget sau | Bắt sự cố (`results/alerts.json`) |
|---|---|---|---|---|---|
| page-fast | 14,4× | 60 / 5 phút | 14,4 × 60 / 43 200 = **2%** | ~50 giờ | fast_burn, page sau 34 phút |
| page-slow | 6× | 360 / 30 phút | 6 × 360 / 43 200 = **5%** | ~5 ngày | slow_burn, page sau 273 phút |
| ticket | 1× | 4320 / 360 phút | 1 × 4320 / 43 200 = **10%** | đúng 30 ngày | chronic, ticket sau 2200 phút |

Nối ngưỡng với số đo (lỗi nền 0,1% ứng với burn ≈ 0,1, theo `BACKGROUND` trong `lab.py`):
- **fast_burn** (25% lỗi → burn ≈ 25): cửa sổ 1 giờ vượt 14,4 khi sự cố đã chiếm 14,4/25 × 60 ≈ 34,6 phút. Đo được `page_delay_min` = 34. Cửa sổ 5 phút vượt ngay từ phút đầu nên không làm chậm. Rule 6× không bắn, vì sự cố chỉ 60 phút nên burn 6 giờ tối đa là 25 × 60/360 ≈ 4,2.
- **slow_burn** (8% → burn ≈ 8): không bao giờ chạm 14,4. Cửa sổ 6 giờ vượt 6 sau 6/8 × 360 = 270 phút. Đo được 273 phút, vẫn trong khung 360 + 60 phút.
- **chronic** (2% + 0,1% nền → burn ≈ 2,1): dưới cả hai ngưỡng page. Cửa sổ 3 ngày vượt 1 khi 2,0·x/4320 + 0,1 > 1, tức x > 1944 phút. Đo được 2200 phút. Phần chậm hơn đến từ lưu lượng ngày/đêm (300 so với 80 req/phút trong `synth_timeline`): burn tính theo request, nên phút đêm có trọng số nhỏ.
- **blip** (30% trong 3 phút → burn 30): cửa sổ 5 phút có burn 30 × 3/5 = 18 > 14,4, nhưng burn trung bình 1 giờ chỉ là 30 × 3/60 = 1,5 (+0,1 nền) < 14,4. Điều kiện AND với cửa sổ dài là thứ chặn page. Blip chỉ tiêu 0,29% budget (`budget_consumed` = 0,0029), không đáng đánh thức ai. Spike 5% trong 1 phút cho burn 5 phút ≈ 1,1, không chạm ngưỡng nào, nên `noise_pages` = 0.

Vai trò của hai cửa sổ:
- Cửa sổ dài quyết định "đủ nghiêm trọng chưa", tức đã tiêu một phần budget đáng kể (2% / 5% / 10%). Nó lọc blip và spike.
- Cửa sổ ngắn (1/12 cửa sổ dài) quyết định "vẫn đang xảy ra không". Khi sự cố hết, burn 5 phút rơi về ~0,1 trong vòng 5 phút và cảnh báo tắt. Nếu chỉ dùng cửa sổ 1 giờ, với fast_burn (burn 25) cảnh báo vẫn còn bắn thêm khoảng 60 − 34,6 ≈ 25 phút sau khi đã khỏi. Lý do: burn 1 giờ chỉ xuống dưới 14,4 khi phần sự cố còn nằm trong cửa sổ ít hơn 14,4/25. Trong thời gian đó on-call tưởng sự cố chưa xong.

Vì sao 1× là ticket chứ không phải page: burn 1 nghĩa là tiêu hết budget đúng vào cuối 30 ngày. SLO vẫn còn giữ được nếu xử lý trong giờ làm việc vài ngày tới, nên không có lý do đánh thức ai giữa đêm. Ngược lại, 14,4× làm cạn budget trong ~50 giờ, nên cần người xử lý ngay.

**E2.** Runbook cảnh báo page-fast:

**Điều kiện bắn:** burn > 14,4 trên cả 1 giờ lẫn 5 phút (`submission/alerts.json`), tức tỉ lệ lỗi > 14,4% liên tục và đã tiêu ≥ 2% budget tháng. Trong mô phỏng, fast_burn (25% lỗi) bắn sau 34 phút (`results/alerts.json`).

**1. Xác nhận (≤ 5 phút)**
- Ack page, mở kênh sự cố, ghi giờ bắt đầu.
- Kiểm burn 5 phút còn > 14,4 không. Nếu đã về dưới ngưỡng, sự cố có thể đã tự hết: chuyển sang theo dõi, không cần đóng ngay.
- Kiểm TPOT: nếu TTFT/lỗi tăng mà TPOT không đổi thì vấn đề nằm ở đường trước token đầu (provider, hàng đợi, retry), không phải ở tốc độ decode.

**2. Chẩn đoán theo `reason`** (trong `*.requests.jsonl`, nhóm theo `reason`, `model`, `tenant`; lần theo một request cụ thể bằng `correlation_id` trong `*.spans.jsonl`, xem `gen_ai.request.model`, `gen_ai.response.model`, `http.response.status_code`, `app.tenant`, `app.attempts`):

| Dấu hiệu | Khả năng | Mẫu đã đo |
|---|---|---|
| Hầu hết vẫn 200 nhưng `attempts` > 1 tăng, một phần nhỏ có `fallback` = true (4/69); chỉ những request thất bại mới còn `reason` = `provider_503` | Provider lỗi ngẫu nhiên | `results/b1-breaker-fix/chaos-errors.requests.jsonl` |
| `model` = fallback-small, `fallback` = true ở gần 100% request (69/69). `reason` để trống vì gateway xoá `reason` khi request thành công, nên không thấy `breaker_open` | Model chính sập | `results/b1-breaker-fix/chaos-outage.requests.jsonl` |
| status 429 với `reason` = `provider_429` (6) **và** `breaker_open` (7): 429 đã làm breaker mở. TTFT không tăng vì policy không retry 429 | Provider cắt rate limit (ITPM) | `results/b1-breaker-fix/chaos-ratelimit.requests.jsonl` |
| `tenant_rate_limit` / `shed` dồn vào một `tenant` (194 `tenant_rate_limit` + 4 `shed` đều của `noisy`) | Tenant ồn | `results/fairness.requests.jsonl` |

**3. Giảm thiểu, theo thứ tự**
1. **Lỗi từ provider (503/504) trên `main-large`:** xác nhận breaker đã mở và traffic sang `fallback-small`. Nếu chưa, hạ `breaker_failure_threshold` hoặc chuyển `primary_model` sang fallback. Bằng chứng: kịch bản outage có success 1,0 với amplification 1,203 (`results/b1-breaker-fix/chaos.json`).
2. **Rate limit từ provider:** không tăng retry, vì chờ `retry-after` làm p95 TTFT lên 1172 ms (`results/b3-wait429/chaos.json`). Chuyển sang fallback cũng không giúp, vì ITPM tính theo API key chứ không theo model, nên `fallback-small` bị cùng giới hạn (`fallback_share` chỉ 0,0145 ở ratelimit, `results/b4-fallback/chaos.json`). Hướng xử lý: xin provider tăng quota, tách key theo tenant, hoặc siết bucket / shed tenant ưu tiên thấp để dồn quota cho tenant quan trọng.
3. **Tenant ồn:** siết `tenant_rate_per_s` riêng cho tenant đó. Bằng chứng: shop good từ 0,1111 lên 0,9722 (`results/fairness.json`).
4. **Quá tải chung:** hạ `max_inflight` để shed sớm, giữ goodput cho request được nhận (phần D: goodput ở 28 req/s là 17,0 so với max 17,0, `results/ramp.csv`).
5. Ghi mọi thay đổi cấu hình kèm giờ vào kênh sự cố.

**4. Escalate**
- Sau 15 phút từ lúc ack mà burn 5 phút chưa giảm: gọi on-call cấp 2 (chủ gateway).
- Lỗi đến từ provider (`provider_503`/429 ở cả hai model): mở ticket khẩn với provider ngay, không chờ.
- Ước tính tiêu > 10% budget tháng: báo SRE lead và product owner để cân nhắc đóng băng deploy.

**5. Đóng**
- Đóng khi burn 5 phút < 14,4 liên tục 30 phút và burn 1 giờ đang giảm.
- Hoàn tác các thay đổi tạm thời (rate, `max_inflight`) có kiểm soát.
- Lên lịch postmortem nếu tiêu > 2% budget.

**E3.** Postmortem sự cố `fast_burn` (không đổ lỗi):

**Tóm tắt.** Ngày 5 lúc 10:00 (phút 7800 trong mô phỏng 30 ngày), 25% request tới gateway CSKH thất bại trong 60 phút. Sự cố tiêu 4,66% error budget 30 ngày (`results/alerts.json` → `incidents.fast_burn.budget_consumed` = 0,0466). Rule page-fast page sau 34 phút. Không có page nhiễu (`noise_pages` = 0).

**Tác động.** Khoảng 300 req/phút ban ngày × 60 phút × 25% ≈ 4 500 khách nhận lỗi thay vì câu trả lời (theo giả định lưu lượng của `synth_timeline` trong `lab.py`). Sự cố tiêu 4,66% budget thay vì 25 × 60/43 200 ≈ 3,5% như khi lưu lượng đều, vì xảy ra vào giờ cao điểm, khi mỗi phút có nhiều request hơn trung bình.

**Timeline** (phút 7800 = 10:00; các bước sau page là *giả định*):
- 10:00: tỉ lệ lỗi tăng lên 25%.
- 10:34: page-fast bắn (`page_delay_min` = 34).
- 10:38 (giả định): on-call ack, thấy `reason` = `provider_503` ở cả hai model.
- 10:45 (giả định): mở ticket khẩn với provider. Breaker và fallback hoạt động nhưng không cứu được vì fallback cùng provider.
- 11:00: provider phục hồi, lỗi về mức nền 0,1%. Burn 5 phút về dưới ngưỡng trong ~5 phút, cảnh báo tắt.

**Nguyên nhân gốc (giả định).** Provider gặp sự cố một phần, trả 503 cho ~25% request trên cả `main-large` và `fallback-small`, vì hai model dùng chung provider và cùng hạ tầng. Policy hiện tại chịu tốt lỗi 503 rải rác 20% trên một model (success 1,0 trong `results/b1-breaker-fix/chaos.json`, kịch bản errors), nhưng không có đường dự phòng nằm ngoài provider này.

**Điều làm tốt.** Page đúng sự cố, không có page nhiễu từ blip hay spike. Cửa sổ ngắn giúp cảnh báo tắt nhanh sau khi hết sự cố.

**Điều chưa tốt.** Sau 34 phút mới phát hiện, tức đã tiêu khoảng 4,66% × 34/60 ≈ 2,6% budget trước khi có người được báo. Hệ thống thiếu dashboard nhóm theo `reason` và `model`, nên phải đọc log thô để chẩn đoán. Fallback không độc lập với provider chính.

**Action items:**

| Việc | Người chịu trách nhiệm | Hạn |
|---|---|---|
| Dashboard lỗi theo `reason`/`model`/`tenant` từ span `gen_ai.*` | SRE on-call | 1 tuần |
| Fallback sang provider/region thứ hai, độc lập với provider chính | Chủ gateway | 1 tháng |
| Thêm rule page burn cao trên cửa sổ ngắn hơn (ví dụ cửa sổ 30 / 3 phút, burn > 14,4; cửa sổ phải là số nguyên vì `lab.py` đọc bằng `int(...)`) để giảm thời gian phát hiện; kiểm lại bằng `lab.py burn` không tăng `noise_pages` | SRE lead | 2 tuần |
| Token bucket dùng chung qua Redis Lua khi chạy nhiều replica (C3) | Chủ gateway | 1 tháng |
| Xác nhận SLA và kênh báo sự cố khẩn với provider | Engineering manager | 2 tuần |


## Ghi chú dùng AI

hướng dẫn làm từng checkpoint
