# Vehicle companion scripts

The existing ArduCopter and BlueBoat bridge entrypoints keep their vehicle-specific
serial, video, navigation, and configuration behavior. Search missions and
navigation geometry live in the repository's `yp_common/` package.

Use Python 3.10 or newer. From a full repository checkout, install the requirements for the chosen bridge
and run its existing script as usual. To copy just a bridge directory to a Pi,
first build a self-contained bundle from the repository root:

```sh
python3 companion_vehicle_software/bundle_bridge.py arducopter /tmp/arducopter_bcs_bridge
python3 companion_vehicle_software/bundle_bridge.py arduplane /tmp/arduplane_bridge
python3 companion_vehicle_software/bundle_bridge.py blueboat /tmp/blueboat_bridge
python3 companion_vehicle_software/bundle_bridge.py apache /tmp/apache_bridge
python3 companion_vehicle_software/bundle_bridge.py px4 /tmp/px4_bridge
python3 companion_vehicle_software/bundle_bridge.py mavros /tmp/mavros_bridge
python3 companion_vehicle_software/bundle_bridge.py umaa /tmp/umaa_bridge
```

Copy the resulting directory to the Pi. Inside that directory, activate your
virtual environment, run `python -m pip install -r requirements.txt`, then start
`python arducopter_bridge_wServer.py`, `python arducopter_bridge.py`, or
`python blueboat_bridge.py`, as appropriate. The ArduCopter web-server variant
continues to read and save `config.json` in its working directory.

The bundle includes `yp_common/`; copying only the source `*_piScripts` folder
without the shared package is no longer sufficient. Make code changes in the
repository and rebuild the bundle to keep deployments consistent. Bundling
requires a new destination directory so an existing Pi configuration is never
overwritten by accident.

Bounded search uses guided or offboard waypoint tracking without uploading a
mission. ArduPlane, Apache V2, the lightweight PX4 MAVROS service, and UMAA do
not support bounded search and reject it. ArduPlane's minimum swath constraint
still applies to its legacy searches. A server delivery acknowledgement does
not confirm that a bridge accepted or executed a command; check bridge logs.
The ArduCopter, BlueBoat, and PX4 web-server bridges default to a 5 m search
waypoint arrival radius. Set `SEARCH_ARRIVAL_RADIUS_M` to override it; if unset,
an existing `SAR_ARRIVAL_RADIUS_M` setting still applies.

The Apache bridge reads corrected water depth from the CHCNAV hydrographic TCP
stream independently of MAVLink. The default endpoint is `192.168.53.254:30001`;
set `hydro_ip` and `hydro_port` in its `config.json` or use the `HYDRO_IP` and
`HYDRO_PORT` environment variables when those settings are absent. Depth is
reported as `water_depth_m` in meters; it becomes null after 10 seconds without
a valid reading or when the stream disconnects.

The UMAA bundle includes the loopback bridge and its diagnostics entrypoint.
Installing its Python requirements is sufficient for loopback operation; a real
RTI deployment also needs the RTI Connext SDK and vehicle-generated DDS types.

The UMAA package is in `umaa_piScripts/`. Its `umaa_bridge.py` entrypoint runs
the YP WebSocket bridge, while `umaa_bridge_wServer.py` adds a local
configuration, restart, and diagnostics page on port `8082`. The default
Compose simulation uses the loopback backend; the optional RTI profile remains
a scaffold until the vehicle's DDS types and command/telemetry mappings are
implemented.
