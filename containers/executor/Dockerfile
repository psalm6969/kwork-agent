ARG SOURCE=packages
FROM node:22-bookworm-slim AS node
FROM python:3.13-slim-bookworm AS packages
WORKDIR /wheels
COPY packages.py /tmp/packages.py
RUN python -I -c "import runpy; runpy.run_path('/tmp/packages.py')['download']('/wheels')"

FROM scratch AS localdeps
COPY wheels/ /wheels/
FROM ${SOURCE} AS dependencies

FROM python:3.13-slim-bookworm
COPY --from=node /usr/lib/x86_64-linux-gnu/libstdc++.so.6* /usr/lib/x86_64-linux-gnu/
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
COPY --from=dependencies /wheels /wheels
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm && node --version && npm --version && python -m pip --version
ENV HOME=/tmp PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_INDEX=1 npm_config_offline=true npm_config_audit=false npm_config_fund=false
WORKDIR /work
USER 65534:65534
