FROM node:20-bookworm-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    chromium ca-certificates libegl1 libgl1-mesa-dri mesa-vulkan-drivers \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY services/virtual_camera_renderer/renderer.mjs services/virtual_camera_renderer/graphics.mjs ./

CMD ["node", "renderer.mjs"]
