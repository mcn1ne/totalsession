"""곁질문에서 도구를 막는 훅. 종료 코드 2가 "차단"이라는 뜻이다."""

import sys

# Windows의 기본 글자 형식은 UTF-8이 아니어서 바이트로 직접 쓴다
sys.stderr.buffer.write("곁질문에서는 도구를 쓸 수 없습니다. 아는 내용으로 답하세요.".encode())
sys.exit(2)
