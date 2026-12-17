import { Suspense } from "react";
import { Canvas } from "@react-three/fiber";
import { Line, OrbitControls, Sphere, useGLTF } from "@react-three/drei";
import { SHIP_MODEL_FORWARD_OFFSET, SHIP_MODEL_SCALE, SHIP_MODEL_URL } from "./shipModel";

interface SceneWaypoint {
  id: string;
  x: number;
  y: number;
  z: number;
  yaw?: number;
}

function ShipModel({ modelUrl }: { modelUrl: string }) {
  const { scene } = useGLTF(modelUrl);
  return <primitive object={scene} scale={SHIP_MODEL_SCALE} rotation={[-Math.PI / 2, 0, 0]} position={[0, -2, SHIP_MODEL_FORWARD_OFFSET]} />;
}

export function WaypointScene({ waypoints, selectedId }: { waypoints: SceneWaypoint[]; selectedId: string | null }) {
  const linePoints = waypoints.map((waypoint) => [-waypoint.x, waypoint.z, waypoint.y] as [number, number, number]);
  return (
    <Canvas camera={{ position: [60, 50, 60], fov: 45 }}>
      <ambientLight intensity={0.5} />
      <directionalLight position={[10, 10, 5]} intensity={1.5} />
      <Suspense fallback={<mesh position={[0, 0, 0]}><boxGeometry args={[2, 2, 2]} /><meshStandardMaterial color="#f97316" wireframe /></mesh>}>
        <ShipModel modelUrl={SHIP_MODEL_URL} />
      </Suspense>
      {waypoints.map((waypoint) => (
        <Sphere key={waypoint.id} position={[-waypoint.x, waypoint.z, waypoint.y]} args={[1.5, 16, 16]}>
          <meshStandardMaterial
            color={waypoint.id === selectedId ? "#38bdf8" : "#ef4444"}
            emissive={waypoint.id === selectedId ? "#38bdf8" : "#ef4444"}
            emissiveIntensity={0.6}
          />
        </Sphere>
      ))}
      {waypoints.map((waypoint) => (
        <group
          key={`${waypoint.id}-yaw`}
          position={[-waypoint.x, waypoint.z, waypoint.y]}
          rotation={[0, -((waypoint.yaw ?? 0) * Math.PI) / 180, 0]}
        >
          <Line points={[[0, 0, 0], [0, 0, 6]]} color={waypoint.id === selectedId ? "#38bdf8" : "#f59e0b"} lineWidth={2} />
          <mesh position={[0, 0, 5.4]} rotation={[Math.PI / 2, 0, 0]}>
            <coneGeometry args={[0.8, 1.8, 12]} />
            <meshStandardMaterial color={waypoint.id === selectedId ? "#38bdf8" : "#f59e0b"} />
          </mesh>
        </group>
      ))}
      {linePoints.length > 1 && <Line points={linePoints} color="#f59e0b" lineWidth={5} />}
      <OrbitControls makeDefault target={[0, 0, 0]} enablePan={false} />
      <gridHelper args={[150, 150, "#334155", "#1e293b"]} position={[0, -2, 0]} />
    </Canvas>
  );
}
