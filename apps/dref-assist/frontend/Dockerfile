# DREF Assist frontend (React + Vite SPA, IFRC GO-styled DREF form + chat UI).
# Source: https://github.com/IFRCGo/DREF-Assist
#
# Builds straight from the app's own GitHub repo (no vendored copy here), then
# serves the static `dist/` output with nginx, same pattern as
# apps/semiautomateddisasterbriefs.
FROM node:20-alpine AS build

WORKDIR /src

RUN apk add --no-cache git \
    && git clone --depth 1 --branch main \
       https://github.com/IFRCGo/DREF-Assist.git .

WORKDIR /src/prototypefrontend/drefprototype
RUN npm ci
RUN npm run build

FROM nginx:1.27-alpine

# SPA (react-router-dom BrowserRouter): unknown paths must fall back to
# index.html instead of nginx's default 404. `/api/*` calls are routed straight
# to the backend Service by the IngressRoute (see dref-assist.yaml), so nginx
# itself doesn't need to proxy anything.
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /src/prototypefrontend/drefprototype/dist /usr/share/nginx/html

EXPOSE 80
