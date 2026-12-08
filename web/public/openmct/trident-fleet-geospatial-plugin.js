/* Open MCT plugin: multi-vehicle geospatial overlay map (Leaflet). Requires window.L and window.openmct. */
(function () {
    'use strict';

    var DEFAULT_CENTER = [38.9822, -76.4819];
    var DEFAULT_ZOOM = 17;
    var MAX_POINTS = 10000;
    var MAX_COMPOSITION_DEPTH = 4;
    var VEHICLE_COLORS = ['#ff6b6b', '#4dabf7', '#ffd43b', '#da77f2', '#69db7c', '#ff922b', '#38d9a9', '#f783ac'];
    var COLOR_STOPS = [[49, 54, 149], [69, 117, 180], [116, 173, 209], [254, 224, 144], [244, 109, 67], [165, 0, 38]];
    var SAFE_URL = /^(\/(?!\/)|https?:\/\/)/i;

    function lerpColor(t) {
        t = Math.min(1, Math.max(0, t));
        var scaled = t * (COLOR_STOPS.length - 1);
        var i = Math.min(COLOR_STOPS.length - 2, Math.floor(scaled));
        var f = scaled - i;
        var a = COLOR_STOPS[i];
        var b = COLOR_STOPS[i + 1];
        return 'rgb(' + [0, 1, 2].map(function (k) { return Math.round(a[k] + (b[k] - a[k]) * f); }).join(',') + ')';
    }

    function gradientCss() {
        var stops = COLOR_STOPS.map(function (_, i) { return lerpColor(i / (COLOR_STOPS.length - 1)) + ' ' + Math.round(100 * i / (COLOR_STOPS.length - 1)) + '%'; });
        return 'linear-gradient(to right, ' + stops.join(', ') + ')';
    }

    function el(tag, props, children) {
        var node = document.createElement(tag);
        Object.keys(props || {}).forEach(function (key) {
            if (key === 'style') { node.style.cssText = props.style; } else if (key === 'text') { node.textContent = props.text; } else { node.setAttribute(key, props[key]); }
        });
        (children || []).forEach(function (child) { node.appendChild(child); });
        return node;
    }

    function hasLatLon(domainObject) {
        var values = domainObject && domainObject.telemetry && domainObject.telemetry.values;
        if (!Array.isArray(values)) { return false; }
        var keys = values.map(function (v) { return v.key; });
        return keys.indexOf('latitude') !== -1 && keys.indexOf('longitude') !== -1;
    }

    function isVehicleObject(domainObject) {
        return !!(domainObject && domainObject.tridentVehicleId);
    }

    function formatNumber(value) {
        return Math.abs(value) >= 1000 || Number.isInteger(value) ? String(Math.round(value * 100) / 100) : value.toFixed(3);
    }

    function MapView(openmct, domainObject) {
        this.openmct = openmct;
        this.domainObject = domainObject;
        this.vehicles = new Map(); // vehicleId -> {color, marker}
        this.fields = new Map(); // field -> {name, units}
        this.points = [];
        this.min = Infinity;
        this.max = -Infinity;
        this.selectedField = null;
        this.unsubscribes = [];
        this.compositions = [];
        this.queryToken = 0;
        this.destroyed = false;
        this.fitted = false;
        this.bounceTimer = null;
    }

    MapView.prototype.show = function (element) {
        var self = this;
        this.root = el('div', { style: 'position:relative;width:100%;height:100%;' });
        this.toolbar = el('div', { style: 'position:absolute;top:8px;left:50px;z-index:1000;background:rgba(20,20,20,0.88);color:#fff;padding:8px 10px;border-radius:6px;font:12px sans-serif;display:flex;gap:12px;align-items:center;' });
        this.select = el('select', { style: 'background:#222;color:#fff;border:1px solid #666;padding:2px 4px;' });
        this.bordersCheckbox = el('input', { type: 'checkbox' });
        this.legendBar = el('div', { style: 'width:160px;height:10px;border-radius:2px;background:' + gradientCss() + ';' });
        this.legendMin = el('span', { text: '-' });
        this.legendMax = el('span', { text: '-' });
        this.legendUnits = el('span', { style: 'opacity:0.7;' });
        this.status = el('span', { style: 'opacity:0.7;' });
        this.toolbar.appendChild(el('label', { text: 'Overlay: ' }, [this.select]));
        this.toolbar.appendChild(el('label', { text: 'Vehicle borders ' }, [this.bordersCheckbox]));
        this.toolbar.appendChild(el('span', { style: 'display:flex;gap:6px;align-items:center;' }, [this.legendMin, this.legendBar, this.legendMax, this.legendUnits]));
        this.toolbar.appendChild(this.status);
        this.mapElement = el('div', { style: 'position:absolute;inset:0;' });
        this.root.appendChild(this.mapElement);
        this.root.appendChild(this.toolbar);
        element.appendChild(this.root);

        this.map = L.map(this.mapElement, { preferCanvas: true }).setView(DEFAULT_CENTER, DEFAULT_ZOOM);
        var satellite = L.tileLayer('/tiles/earth/{z}/{x}/{y}.png', { maxZoom: 19, attribution: 'Satellite' });
        var street = L.tileLayer('/tiles/osm/{z}/{x}/{y}.png', { maxZoom: 19, attribution: '&copy; OpenStreetMap contributors' });
        satellite.addTo(this.map);
        L.control.layers({ Satellite: satellite, Street: street }).addTo(this.map);
        this.pointLayer = L.layerGroup().addTo(this.map);
        this.vehicleLayer = L.layerGroup().addTo(this.map);

        this.select.addEventListener('change', this.onSelect = function () { self.setField(self.select.value); });
        this.bordersCheckbox.addEventListener('change', this.onBordersChange = function () {
            var style = self.bordersCheckbox.checked ? { stroke: true, weight: 1.5 } : { stroke: false };
            self.points.forEach(function (point) { point.marker.setStyle(style); });
        });
        this.onBounds = function (bounds, isTick) {
            if (isTick) { return; }
            clearTimeout(self.bounceTimer);
            self.bounceTimer = setTimeout(function () { self.queryHistory(); }, 300);
        };
        this.onClock = function () { self.resubscribe(); };
        openmct.time.on('bounds', this.onBounds);
        openmct.time.on('clock', this.onClock);

        this.watch(this.domainObject, 0);
        setTimeout(function () { if (self.map) { self.map.invalidateSize(); } }, 0);
    };

    MapView.prototype.watch = function (object, depth) {
        var self = this;
        if (isVehicleObject(object) || object.tridentField) {
            this.register(object);
        }
        var composition = depth < MAX_COMPOSITION_DEPTH ? this.openmct.composition.get(object) : undefined;
        if (!composition) { return; }
        var onAdd = function (child) { self.watch(child, depth + 1); };
        var onRemove = function () { self.rebuild(); };
        composition.on('add', onAdd);
        composition.on('remove', onRemove);
        this.compositions.push({ composition: composition, onAdd: onAdd, onRemove: onRemove });
        composition.load();
    };

    MapView.prototype.rebuild = function () {
        var self = this;
        this.releaseCompositions();
        this.vehicles.forEach(function (v) { self.vehicleLayer.removeLayer(v.marker); });
        this.vehicles.clear();
        this.fields.clear();
        this.refreshSelect();
        this.watch(this.domainObject, 0);
    };

    MapView.prototype.releaseCompositions = function () {
        this.compositions.forEach(function (c) {
            c.composition.off('add', c.onAdd);
            c.composition.off('remove', c.onRemove);
        });
        this.compositions = [];
    };

    MapView.prototype.register = function (object) {
        var vehicleId = object.tridentVehicleId;
        var changed = false;
        if (vehicleId && !this.vehicles.has(vehicleId)) {
            var color = VEHICLE_COLORS[this.vehicles.size % VEHICLE_COLORS.length];
            var marker = L.circleMarker(DEFAULT_CENTER, { radius: 6, color: color, weight: 1.5, fillColor: '#fff', fillOpacity: 0.9 });
            marker.bindTooltip(vehicleId, { permanent: true, direction: 'top', offset: [0, -8] });
            this.vehicles.set(vehicleId, { color: color, marker: marker, placed: false });
            changed = true;
        }
        if (object.tridentField && !object.tridentString && !this.fields.has(object.tridentField)) {
            this.fields.set(object.tridentField, { name: object.tridentName || object.tridentField, units: object.tridentUnits || '' });
            changed = true;
        }
        if (changed) { this.refreshSelect(); }
    };

    MapView.prototype.fieldLabel = function (key) {
        var f = this.fields.get(key);
        return f ? f.name + (f.units ? ' (' + f.units + ')' : '') : key;
    };

    MapView.prototype.refreshSelect = function () {
        var self = this;
        var keys = Array.from(this.fields.keys()).filter(function (k) { return k !== 'latitude' && k !== 'longitude'; });
        keys.sort(function (a, b) { return self.fieldLabel(a).localeCompare(self.fieldLabel(b)); });
        while (this.select.firstChild) { this.select.removeChild(this.select.firstChild); }
        keys.forEach(function (key) {
            var option = el('option', { value: key, text: self.fieldLabel(key) });
            self.select.appendChild(option);
        });
        var preferred = ['radiation_cps', 'water_depth_m'].filter(function (k) { return keys.indexOf(k) !== -1; })[0];
        var next = keys.indexOf(this.selectedField) !== -1 ? this.selectedField : (preferred || keys[0] || null);
        this.select.value = next || '';
        this.status.textContent = this.vehicles.size + ' vehicle(s)';
        this.selectedField = next;
        this.legendUnits.textContent = next && this.fields.get(next) ? this.fields.get(next).units : '';
        // Composition loads fire many add events; coalesce into one query and one set of subscriptions.
        clearTimeout(this.refreshTimer);
        this.refreshTimer = setTimeout(function () { self.queryHistory(); self.resubscribe(); }, 100);
    };

    MapView.prototype.setField = function (field) {
        this.selectedField = field || null;
        this.legendUnits.textContent = field && this.fields.get(field) ? this.fields.get(field).units : '';
        this.queryHistory();
        this.resubscribe();
    };

    MapView.prototype.clearPoints = function () {
        this.pointLayer.clearLayers();
        this.points = [];
        this.min = Infinity;
        this.max = -Infinity;
        this.updateLegend();
    };

    MapView.prototype.updateLegend = function () {
        var has = Number.isFinite(this.min);
        this.legendMin.textContent = has ? formatNumber(this.min) : '-';
        this.legendMax.textContent = has ? formatNumber(this.max) : '-';
    };

    MapView.prototype.colorFor = function (value) {
        var span = this.max - this.min;
        return lerpColor(span > 0 ? (value - this.min) / span : 0.5);
    };

    MapView.prototype.describe = function (point) {
        var f = this.fields.get(this.selectedField) || { name: this.selectedField, units: '' };
        var box = el('div', { style: 'font:12px sans-serif;' }, [
            el('div', { style: 'font-weight:bold;', text: point.vehicleId }),
            el('div', { text: f.name + ': ' + formatNumber(point.value) + (f.units ? ' ' + f.units : '') }),
            el('div', { text: point.lat.toFixed(6) + ', ' + point.lon.toFixed(6) })
        ]);
        if (point.artifactUrl && SAFE_URL.test(point.artifactUrl)) {
            var link = el('a', { href: point.artifactUrl, target: '_blank', rel: 'noopener noreferrer', text: point.artifactType || 'artifact' });
            box.appendChild(link);
            var isImage = /^image\//i.test(point.artifactType || '') || /\.(png|jpe?g|gif|webp)$/i.test(point.artifactUrl);
            if (isImage) {
                var img = el('img', { src: point.artifactUrl, loading: 'lazy', alt: 'artifact preview', style: 'display:block;max-width:220px;max-height:160px;margin-top:4px;' });
                link.appendChild(img);
            }
        }
        return box;
    };

    MapView.prototype.addPoint = function (point) {
        var expanded = false;
        if (point.value < this.min) { this.min = point.value; expanded = true; }
        if (point.value > this.max) { this.max = point.value; expanded = true; }
        var vehicle = this.vehicles.get(point.vehicleId);
        var marker = L.circleMarker([point.lat, point.lon], {
            radius: 5,
            stroke: false,
            color: vehicle ? vehicle.color : '#fff',
            fillColor: this.colorFor(point.value),
            fillOpacity: 0.9
        });
        if (this.bordersCheckbox.checked) { marker.setStyle({ stroke: true, weight: 1.5 }); }
        marker.bindTooltip(this.describe(point));
        if (point.artifactUrl) { marker.bindPopup(this.describe(point)); }
        point.marker = marker;
        marker.addTo(this.pointLayer);
        this.points.push(point);
        if (this.points.length > MAX_POINTS) {
            this.pointLayer.removeLayer(this.points.shift().marker);
        }
        if (expanded) { this.recolor(); this.updateLegend(); }
    };

    MapView.prototype.recolor = function () {
        var self = this;
        this.points.forEach(function (p) { p.marker.setStyle({ fillColor: self.colorFor(p.value) }); });
    };

    MapView.prototype.moveVehicle = function (point) {
        var vehicle = this.vehicles.get(point.vehicleId);
        if (!vehicle) { return; }
        vehicle.marker.setLatLng([point.lat, point.lon]);
        if (!vehicle.placed) {
            vehicle.placed = true;
            vehicle.marker.addTo(this.vehicleLayer);
        }
    };

    // Frames every data point and placed vehicle once, so the initial view shows all plotted data.
    MapView.prototype.fitToData = function () {
        if (this.fitted || !this.map) { return; }
        var latlngs = this.points.map(function (p) { return [p.lat, p.lon]; });
        this.vehicles.forEach(function (v) { if (v.placed) { latlngs.push(v.marker.getLatLng()); } });
        if (latlngs.length === 0) { return; }
        this.fitted = true;
        if (latlngs.length === 1) {
            this.map.setView(latlngs[0], this.map.getZoom());
        } else {
            this.map.fitBounds(L.latLngBounds(latlngs), { padding: [40, 40], maxZoom: 19 });
        }
    };

    MapView.prototype.toPoint = function (record, vehicleId) {
        var value = Number(record.value);
        var lat = Number(record.latitude);
        var lon = Number(record.longitude);
        if (record.value === null || !Number.isFinite(value) || !Number.isFinite(lat) || !Number.isFinite(lon)) { return null; }
        return {
            vehicleId: vehicleId || record.vehicle_id,
            time: record.timestamp !== undefined ? record.timestamp : record.utc,
            lat: lat,
            lon: lon,
            value: value,
            artifactUrl: record.artifact_url,
            artifactType: record.artifact_type
        };
    };

    MapView.prototype.queryHistory = function () {
        var self = this;
        var field = this.selectedField;
        var token = ++this.queryToken;
        this.clearPoints();
        if (!field || this.vehicles.size === 0) { return; }
        var bounds = this.openmct.time.bounds();
        var params = new URLSearchParams({
            field: field,
            start: String(Math.floor(bounds.start)),
            end: String(Math.ceil(bounds.end)),
            vehicle_ids: Array.from(this.vehicles.keys()).join(',')
        });
        fetch('/api/openmct/fleet-geospatial?' + params.toString())
            .then(function (res) { return res.ok ? res.json() : []; })
            .then(function (rows) {
                if (self.destroyed || token !== self.queryToken || !Array.isArray(rows)) { return; }
                rows.forEach(function (row) {
                    var point = self.toPoint(row);
                    if (point && self.vehicles.has(point.vehicleId)) { self.addPoint(point); }
                });
                self.points.forEach(function (p) { self.moveVehicle(p); });
                self.fitToData();
                self.updateLegend();
            })
            .catch(function () { /* leave map empty */ });
    };

    MapView.prototype.resubscribe = function () {
        var self = this;
        this.unsubscribes.forEach(function (fn) { fn(); });
        this.unsubscribes = [];
        var field = this.selectedField;
        if (!field || !this.openmct.time.clock()) { return; }
        this.vehicles.forEach(function (vehicle, vehicleId) {
            var identifier = { namespace: 'trident.fleet', key: vehicleId + '::' + field };
            self.openmct.objects.get(identifier).then(function (pointObject) {
                if (self.destroyed || self.selectedField !== field || self.vehicles.get(vehicleId) !== vehicle) { return; }
                var unsubscribe = self.openmct.telemetry.subscribe(pointObject, function (datum) {
                    var point = self.toPoint(datum, vehicleId);
                    if (!point) { return; }
                    self.addPoint(point);
                    self.moveVehicle(point);
                    self.fitToData();
                });
                if (self.destroyed || self.selectedField !== field) { unsubscribe(); } else { self.unsubscribes.push(unsubscribe); }
            }).catch(function () { /* object not available */ });
        });
    };

    MapView.prototype.destroy = function () {
        this.destroyed = true;
        clearTimeout(this.bounceTimer);
        clearTimeout(this.refreshTimer);
        this.openmct.time.off('bounds', this.onBounds);
        this.openmct.time.off('clock', this.onClock);
        this.unsubscribes.forEach(function (fn) { fn(); });
        this.unsubscribes = [];
        this.releaseCompositions();
        if (this.select) { this.select.removeEventListener('change', this.onSelect); }
        if (this.bordersCheckbox) { this.bordersCheckbox.removeEventListener('change', this.onBordersChange); }
        if (this.map) { this.map.remove(); this.map = null; }
        if (this.root && this.root.parentNode) { this.root.parentNode.removeChild(this.root); }
        this.points = [];
        this.vehicles.clear();
    };

    window.TridentFleetGeospatialPlugin = function () {
        return function install(mct) {
            mct.objectViews.addProvider({
                key: 'trident-fleet-geospatial-map',
                name: 'Fleet Geospatial Overlay Map',
                cssClass: 'icon-object',
                canView: function (domainObject) {
                    return !!mct.composition.get(domainObject) || isVehicleObject(domainObject) || hasLatLon(domainObject);
                },
                priority: function () {
                    return mct.priority && mct.priority.LOW !== undefined ? mct.priority.LOW : -1;
                },
                view: function (domainObject) {
                    return new MapView(mct, domainObject);
                }
            });
        };
    };
}());
