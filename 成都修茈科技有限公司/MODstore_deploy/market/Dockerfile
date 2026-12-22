FROM node:24-alpine AS build

WORKDIR /repo/成都修茈科技有限公司/MODstore_deploy/market
COPY ["成都修茈科技有限公司/MODstore_deploy/market/", "./"]
# 同源源码复用：拷入完整宿主前端源码（数据库/桌面端/管理端共用同一套页面与组件）
COPY ["xc/frontend/src/", "/repo/xc/frontend/src/"]
COPY ["xc/mods/bridge/", "/repo/xc/mods/bridge/"]
COPY ["xc/frontend/public/font-awesome/fonts/fontawesome-webfont.woff2", "/repo/xc/frontend/public/font-awesome/fonts/"]
RUN npm install -g npm@11.13.0 && npm ci
RUN npm run build

FROM nginx:1.27-alpine

COPY ["成都修茈科技有限公司/MODstore_deploy/market/nginx-errors/", "/etc/nginx/errors/"]
COPY ["成都修茈科技有限公司/MODstore_deploy/market/nginx-snippets/", "/etc/nginx/snippets/"]
COPY ["成都修茈科技有限公司/MODstore_deploy/market/nginx.conf", "/etc/nginx/conf.d/default.conf"]
COPY --from=build /repo/成都修茈科技有限公司/MODstore_deploy/market/dist /usr/share/nginx/html/market

EXPOSE 80
