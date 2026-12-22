FROM python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
# install.sh is also what CI's service job runs on this same base, so a change
# to the runtime goes through the tests before it reaches an image.
# `camoufox fetch` reads GITHUB_TOKEN. A build given the secret GITHUB_TOKEN
# (docker build --secret id=GITHUB_TOKEN,env=...) passes it to this step
# alone, and it is kept in no layer. Without the secret the variable is empty,
# and the fetch goes unauthenticated.
COPY requirements.txt install.sh browser.lock /app/
RUN --mount=type=secret,id=GITHUB_TOKEN,env=GITHUB_TOKEN sh /app/install.sh /app/requirements.txt
# The -vnc variant, for the VNC handoff (HANDOFF_VNC): docker build
# --build-arg VNC=on. It adds TigerVNC's X server (GPL-2.0), noVNC's library
# (MPL-2.0) and the browser policies for a person at the VNC view. The default,
# off, adds nothing. Both variants share every layer above this one.
ARG VNC=off
COPY novnc.lock vnc-policies.json /app/
RUN sh /app/install.sh --vnc "$VNC" /app/requirements.txt
COPY --chmod=0755 entrypoint.sh /app/entrypoint.sh
COPY service.py worker_main.py /app/
COPY rynocrawl /app/rynocrawl
USER camoufox
# The browser keeps its profiles in ~/.camoufox and stops if it cannot make the
# directory, as under a read-only root. The smoke run makes it; install -d
# holds its owner and mode whatever a later browser does.
RUN DATA_DIR=/tmp/smoke python -I /app/service.py --smoke \
  && install -d -m 0700 /home/camoufox/.camoufox
# The container starts as root for one reason: the entrypoint loads the egress
# rules, which takes NET_ADMIN, and then drops to camoufox with no capabilities
# before it runs anything. Run it with NET_ADMIN, SETUID, SETGID and SETPCAP,
# and with no user setting.
USER root
ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["python", "-I", "/app/service.py"]
# Docker starts a health check as the image's user, root, outside the
# entrypoint: --drop-only runs it as camoufox, under the rules already loaded.
HEALTHCHECK --interval=30s --timeout=25s --start-period=60s --retries=3 \
  CMD ["/app/entrypoint.sh", "--drop-only", "python", "-I", "/app/service.py", "--health"]
