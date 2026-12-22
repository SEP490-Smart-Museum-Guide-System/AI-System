# Tự động triển khai AI lên Hugging Face

Workflow `Deploy AI to Hugging Face` đồng bộ hai Space hiện có từ mã nguồn nhánh `main`.

| Space | Chức năng |
| --- | --- |
| `Trungnam1644/smgs-ai-quiz` | Quiz và thuyết minh |
| `Trungnam1644/smgs-ai-guide` | Chatbot và tour cá nhân hóa |

## Cấu hình một lần

1. Tạo token tại [Hugging Face Access Tokens](https://huggingface.co/settings/tokens), cấp quyền ghi cho cả hai Space.
2. Trong repo GitHub `AI-System`, mở **Settings → Secrets and variables → Actions → New repository secret**.
3. Đặt tên `HF_TOKEN` và nhập token. Không đưa token vào mã nguồn.
4. Mở **Actions → Deploy AI to Hugging Face → Run workflow** để triển khai thủ công. Chọn `all`, `quiz` hoặc `guide`.

## Hoạt động

- Push vào `main` khi các file AI Chat, AI Tour, Gradio hoặc công cụ triển khai liên quan thay đổi sẽ chạy kiểm thử rồi đồng bộ cả hai Space.
- Mỗi Space nhận bundle theo danh sách file cho phép của `prepare-hf-space.py`. HF tự build lại khi nội dung thay đổi.
- Workflow cập nhật file trùng tên, giữ các file khác và giữ Secrets, phần cứng của Space. Mã trên GitHub là nguồn chuẩn cho các file được xuất. Hãy đưa sửa đổi trực tiếp trên HF về GitHub trước lần đồng bộ tiếp theo.
- Xem log tại GitHub Actions và trạng thái build trên trang từng Space. Workflow xác nhận upload, chưa xác nhận inference hoặc hạn mức ZeroGPU.
- Các dịch vụ Azure và Space ngoài hai mục trên không thuộc workflow này.

Kiểm tra bundle tại máy bằng `python tools/deploy-hf-spaces.py quiz --dry-run` hoặc đổi `quiz` thành `guide`.
