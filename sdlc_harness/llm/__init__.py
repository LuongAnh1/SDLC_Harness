"""Biên gọi LLM dùng chung cho các agent của Harness.

Package chuẩn hóa completion, structured output và fake response dùng trong
test, đồng thời cô lập giao thức Chat Completions khỏi agent. Nó không chọn
workflow, profile dự án hay tự diễn giải artifact nghiệp vụ.
"""
