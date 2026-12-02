FROM python:3.12-alpine3.21@sha256:d4f9227f21409479c7fe92288f2e40b1a56ae591c8ad3b5446dfeaef90f67857
RUN apk add --no-cache git openrc && ln -s /usr/local/bin/python3 /usr/bin/python3
COPY requirements.txt .github/ci/runtime-constraints.txt /ci/
RUN python -m pip install --disable-pip-version-check --no-cache-dir \
    -r /ci/requirements.txt -c /ci/runtime-constraints.txt
