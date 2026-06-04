# OCP-V Descheduler VM Tester — controller image.
# UBI9 + Python 3; runs the FastAPI controller and serves the GUI.
FROM registry.access.redhat.com/ubi9/python-311:latest

WORKDIR /app

# Dependencies first for layer caching.
COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --no-cache-dir -r /app/backend/requirements.txt

# App sources. guest-agent/ MUST be included — its stress_agent.py is read at
# runtime and injected into each VM via cloud-init.
COPY backend/ /app/backend/
COPY frontend/ /app/frontend/
COPY guest-agent/ /app/guest-agent/

ENV FRONTEND_DIR=/app/frontend \
    GUEST_AGENT_PATH=/app/guest-agent/stress_agent.py \
    PYTHONUNBUFFERED=1

EXPOSE 8080

# OpenShift runs containers with an arbitrary non-root UID; the ubi9/python
# base already handles group-writable dirs, so no extra USER fiddling needed.
CMD ["uvicorn", "backend.app:app", "--host", "0.0.0.0", "--port", "8080"]
