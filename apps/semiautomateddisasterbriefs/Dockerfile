# Semi-Automated Disaster Briefs annex generator (React + Vite SPA).
# Source: https://github.com/noahsc0tt/COMP0016_2025_Team22_SemiAutomatedDisasterBriefs
#
# Builds straight from the app's own GitHub repo (no vendored copy here), then
# serves the static `dist/` output with nginx, per that repo's README.
FROM node:20-alpine AS build

WORKDIR /src

RUN apk add --no-cache git \
    && git clone --depth 1 --branch main \
       https://github.com/noahsc0tt/COMP0016_2025_Team22_SemiAutomatedDisasterBriefs.git .

RUN npm ci
RUN npm run build

FROM nginx:1.27-alpine

# SPA (react-router-dom BrowserRouter): unknown paths must fall back to
# index.html instead of nginx's default 404.
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /src/dist /usr/share/nginx/html

EXPOSE 80
