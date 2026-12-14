FROM python:3.13-slim-bookworm@sha256:a5a7017efc5969e00ae2b91c8eb0631049a569652aa4ffc4501769049ae45c72
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
# install.sh is also what CI's service job runs on this same base, so a change
# to the runtime goes through the tests before it reaches an image.
COPY requirements.txt install.sh browser.lock /app/
RUN sh /app/install.sh /app/requirements.txt
USER camoufox
COPY service.py /app/service.py
COPY rynocrawl /app/rynocrawl
RUN DATA_DIR=/tmp/smoke python -I /app/service.py --smoke
EXPOSE 3000
CMD ["python", "-I", "/app/service.py"]
