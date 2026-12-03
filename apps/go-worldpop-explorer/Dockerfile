# GO x WorldPop explorer — single-file Python app, stdlib http.server only.
# rasterio's wheel bundles its own GDAL build, so no system GDAL packages
# are needed here.
FROM python:3.12-slim

WORKDIR /app

# Unbuffered stdout so startup/progress messages show up in `docker compose logs`
# right away instead of sitting in Python's block buffer.
ENV PYTHONUNBUFFERED=1

# rasterio's wheel bundles its own GDAL but still dynamically links libexpat,
# which python:3.12-slim doesn't ship.
RUN apt-get update && apt-get install -y --no-install-recommends libexpat1 \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir rasterio numpy

COPY go_worldpop_explorer.py .

# Downloaded rasters + the box-result cache live here; mount it as a volume
# (see docker-compose.yml) so they survive container rebuilds/restarts.
RUN mkdir -p /data/worldpop_rasters

EXPOSE 8765

# --host 0.0.0.0 is required in a container: the script binds to 127.0.0.1
# by default, which would be unreachable from outside the container.
# --no-browser: there's no desktop/browser inside the container.
ENTRYPOINT ["python", "go_worldpop_explorer.py"]
CMD ["--host", "0.0.0.0", "--no-browser", \
     "--data-dir", "/data/worldpop_rasters", "--cache", "/data/go_worldpop_cache.json"]
