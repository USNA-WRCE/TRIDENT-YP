FROM node:20-alpine AS openmct
WORKDIR /openmct
RUN npm config set fetch-retries 5 \
	&& npm config set fetch-retry-mintimeout 20000 \
	&& npm config set fetch-retry-maxtimeout 120000 \
	&& npm init -y >/dev/null \
	&& npm install --no-audit --no-fund openmct@2.2.0 cesium@1.124.0 \
	&& test -f node_modules/openmct/dist/openmct.js \
	&& test -f node_modules/cesium/Build/Cesium/Cesium.js

FROM node:20-alpine AS build

WORKDIR /app
COPY package.json package-lock.json* ./
RUN npm config set fetch-retries 5 \
	&& npm config set fetch-retry-mintimeout 20000 \
	&& npm config set fetch-retry-maxtimeout 120000 \
	&& npm ci --no-audit --no-fund
COPY . .
RUN npm run build

FROM nginx:1.27-alpine
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html
COPY --from=openmct /openmct/node_modules/openmct/dist /usr/share/nginx/html/vendor/openmct
COPY --from=openmct /openmct/node_modules/cesium/Build/Cesium /usr/share/nginx/html/vendor/cesium
COPY --from=build /app/node_modules/leaflet/dist /usr/share/nginx/html/vendor/leaflet
EXPOSE 80
