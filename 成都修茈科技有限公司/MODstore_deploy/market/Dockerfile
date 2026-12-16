FROM node:24-alpine AS build

WORKDIR /repo/成都修茈科技有限公司/MODstore_deploy/market
COPY ["成都修茈科技有限公司/MODstore_deploy/market/", "./"]
COPY ["xc/frontend/src/constants/marketCatalogClassification.ts", "xc/frontend/src/constants/modStoreNavigation.ts", "xc/frontend/src/constants/officeEmployeePack.ts", "/repo/xc/frontend/src/constants/"]
COPY ["xc/frontend/src/domain/llm/providerCredential.ts", "xc/frontend/src/domain/llm/types.ts", "xc/frontend/src/domain/llm/llmCatalogModelHelpers.ts", "xc/frontend/src/domain/llm/llmPricingDisplay.ts", "xc/frontend/src/domain/llm/llmMedia.ts", "xc/frontend/src/domain/llm/llmModels.ts", "xc/frontend/src/domain/llm/llmProviderHealth.ts", "xc/frontend/src/domain/llm/defaultEmployeeLlm.ts", "/repo/xc/frontend/src/domain/llm/"]
COPY ["xc/frontend/src/views/mod-store/MarketStoreSurface.vue", "xc/frontend/src/views/mod-store/mod-store.css", "/repo/xc/frontend/src/views/mod-store/"]
COPY ["xc/frontend/src/utils/employeeAvatar.ts", "xc/frontend/src/utils/systemModIcon.ts", "xc/frontend/src/utils/dutyGraph.ts", "xc/frontend/src/utils/mermaidSanitize.ts", "/repo/xc/frontend/src/utils/"]
COPY ["xc/frontend/src/assets/system-mod-icons/", "/repo/xc/frontend/src/assets/system-mod-icons/"]
COPY ["xc/frontend/src/assets/avatars/employees/", "/repo/xc/frontend/src/assets/avatars/employees/"]
COPY ["xc/frontend/src/styles/font-awesome.bundle.css", "/repo/xc/frontend/src/styles/"]
COPY ["xc/frontend/public/font-awesome/fonts/fontawesome-webfont.woff2", "/repo/xc/frontend/public/font-awesome/fonts/"]
RUN npm install -g npm@11.13.0 && npm ci
RUN npm run build

FROM nginx:1.27-alpine

COPY ["成都修茈科技有限公司/MODstore_deploy/market/nginx-errors/", "/etc/nginx/errors/"]
COPY ["成都修茈科技有限公司/MODstore_deploy/market/nginx-snippets/", "/etc/nginx/snippets/"]
COPY ["成都修茈科技有限公司/MODstore_deploy/market/nginx.conf", "/etc/nginx/conf.d/default.conf"]
COPY --from=build /repo/成都修茈科技有限公司/MODstore_deploy/market/dist /usr/share/nginx/html/market

EXPOSE 80
