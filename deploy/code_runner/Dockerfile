# Sandbox image for code written by the Developer employee. Build it on the
# server: docker build -t nex-code-sandbox:1 deploy/code_runner
FROM node:22-slim AS node
FROM python:3.13-slim
COPY --from=node /usr/local/bin/node /usr/local/bin/node
RUN python -m pip install --no-cache-dir --only-binary=:all: pytest==9.2.0
COPY sandbox.py /sandbox.py
RUN mkdir /work
USER 65534:65534
WORKDIR /work
ENTRYPOINT ["python", "-I", "/sandbox.py"]
