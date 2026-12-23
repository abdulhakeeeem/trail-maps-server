FROM python:3.13-slim
WORKDIR /app
RUN pip install --no-cache-dir "google-auth[requests]>=2.40,<3"
COPY live.py entitlements.py privacy.html support.html ./
# Runs as a normal user; the data volume is the only place it writes.
RUN useradd --uid 10001 live && mkdir /livedata && chown live /livedata
USER live
EXPOSE 8090
CMD ["python", "live.py"]
