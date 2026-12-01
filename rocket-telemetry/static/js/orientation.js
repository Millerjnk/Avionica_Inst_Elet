/* Visualização 3D do foguete com Three.js local.
 *
 * Convenção (a mesma do backend):
 *   - NED: X=Norte, Y=Leste, Z=baixo (referencial inercial)
 *   - corpo FRD: X=nariz, Y=direita, Z=baixo
 *   - quatérnion (w, x, y, z) = rotação ativa corpo -> NED
 *
 * O modelo é construído no espaço do Three.js com o nariz em -Z, a direita
 * do corpo em +X e o "ventre" em -Y. A matriz M converte coordenadas NED para
 * o espaço visual: three = (E, -D, -N). A rotação aplicada ao modelo é
 * M * R_ned * M^T, preservando a orientação física.
 */
import * as THREE from "../vendor/three/three.module.min.js";

const container = document.getElementById("orientation-canvas");

function fallback(message) {
  if (container) {
    const div = document.createElement("div");
    div.className = "orientation-fallback";
    div.textContent = message;
    container.appendChild(div);
  }
  const noop = () => {};
  window.RocketOrientation = {
    update: noop,
    clear: noop,
    setPaused: noop,
    isReady: () => false,
  };
  window.dispatchEvent(new CustomEvent("rocket-orientation-ready"));
}

function eulerFromQuaternion(q) {
  const norm = Math.hypot(q.w, q.x, q.y, q.z);
  if (!Number.isFinite(norm) || norm < 1e-9) return null;
  const w = q.w / norm;
  const x = q.x / norm;
  const y = q.y / norm;
  const z = q.z / norm;
  const sinr = 2 * (w * x + y * z);
  const cosr = 1 - 2 * (x * x + y * y);
  const sinp = Math.max(-1, Math.min(1, 2 * (w * y - z * x)));
  const siny = 2 * (w * z + x * y);
  const cosy = 1 - 2 * (y * y + z * z);
  const toDeg = 180 / Math.PI;
  return {
    roll: Math.atan2(sinr, cosr) * toDeg,
    pitch: Math.asin(sinp) * toDeg,
    yaw: Math.atan2(siny, cosy) * toDeg,
  };
}

function nedQuaternionToThree(q) {
  const w = q.w;
  const x = q.x;
  const y = q.y;
  const z = q.z;
  const m = new THREE.Matrix4().set(
    1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y), 0,
    2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x), 0,
    2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y), 0,
    0, 0, 0, 1,
  );
  const map = new THREE.Matrix4().set(
    0, 1, 0, 0,
    0, 0, -1, 0,
    -1, 0, 0, 0,
    0, 0, 0, 1,
  );
  const mapT = map.clone().transpose();
  const converted = map.clone().multiply(m).multiply(mapT);
  return new THREE.Quaternion().setFromRotationMatrix(converted);
}

function buildRocket() {
  const group = new THREE.Group();

  const bodyMaterial = new THREE.MeshStandardMaterial({
    color: 0xc7d2e1,
    metalness: 0.62,
    roughness: 0.33,
  });
  const accentMaterial = new THREE.MeshStandardMaterial({
    color: 0x38bdf8,
    emissive: 0x0b4a66,
    emissiveIntensity: 0.65,
    metalness: 0.35,
    roughness: 0.28,
  });
  const finMaterial = new THREE.MeshStandardMaterial({
    color: 0x64748b,
    metalness: 0.5,
    roughness: 0.42,
  });

  const body = new THREE.Mesh(
    new THREE.CylinderGeometry(0.3, 0.33, 2.2, 28),
    bodyMaterial,
  );
  body.rotation.x = Math.PI / 2;
  group.add(body);

  const nose = new THREE.Mesh(new THREE.ConeGeometry(0.3, 0.78, 28), accentMaterial);
  nose.rotation.x = -Math.PI / 2;
  nose.position.z = -1.49;
  group.add(nose);

  const engine = new THREE.Mesh(
    new THREE.CylinderGeometry(0.2, 0.27, 0.36, 20),
    finMaterial,
  );
  engine.rotation.x = Math.PI / 2;
  engine.position.z = 1.2;
  group.add(engine);

  const band = new THREE.Mesh(
    new THREE.TorusGeometry(0.31, 0.012, 8, 32),
    accentMaterial,
  );
  band.position.z = -0.55;
  group.add(band);

  for (let index = 0; index < 4; index += 1) {
    const angle = Math.PI / 4 + index * (Math.PI / 2);
    const fin = new THREE.Mesh(new THREE.BoxGeometry(0.5, 0.035, 0.52), finMaterial);
    fin.position.set(Math.cos(angle) * 0.43, Math.sin(angle) * 0.43, 0.9);
    fin.rotation.z = angle;
    group.add(fin);
  }

  return group;
}

function init() {
  if (!container) return;
  if (typeof THREE.WebGLRenderer !== "function") {
    fallback("Three.js indisponível.");
    return;
  }

  let renderer;
  try {
    renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
  } catch (error) {
    fallback("WebGL não está disponível neste navegador. A orientação numérica continua ativa.");
    return;
  }

  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  renderer.setSize(container.clientWidth || 360, container.clientHeight || 320);
  renderer.outputColorSpace = THREE.SRGBColorSpace;
  container.appendChild(renderer.domElement);

  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(
    38,
    (container.clientWidth || 360) / (container.clientHeight || 320),
    0.1,
    120,
  );
  camera.position.set(4.6, 3.4, 6.4);
  camera.lookAt(0, 0, 0);

  scene.add(new THREE.HemisphereLight(0xd8efff, 0x0b1524, 1.55));
  const key = new THREE.DirectionalLight(0xffffff, 2.2);
  key.position.set(4, 7, 5);
  scene.add(key);
  const rim = new THREE.DirectionalLight(0x38bdf8, 1.1);
  rim.position.set(-5, 2, -6);
  scene.add(rim);

  const grid = new THREE.GridHelper(12, 12, 0x1f3a5c, 0x122237);
  grid.position.y = -2.05;
  grid.material.opacity = 0.55;
  grid.material.transparent = true;
  scene.add(grid);

  const rocket = buildRocket();
  scene.add(rocket);

  const initial = new THREE.Quaternion().setFromEuler(
    new THREE.Euler(Math.PI / 2, 0, 0, "XYZ"),
  );
  rocket.quaternion.copy(initial);

  const target = initial.clone();
  let hasTarget = true;
  let smooth = true;
  let lastEuler = null;

  const overlay = document.createElement("div");
  overlay.className = "orientation-fallback";
  overlay.textContent = "Aguardando dados de orientação (quaternion)…";
  container.appendChild(overlay);

  const statusEl = document.getElementById("orientation-state");
  const rollEl = document.getElementById("roll-value");
  const pitchEl = document.getElementById("pitch-value");
  const yawEl = document.getElementById("yaw-value");

  function setStatus(text) {
    if (statusEl) statusEl.textContent = text;
  }

  function setEuler(euler) {
    const digits = 1;
    if (!euler) {
      if (rollEl) rollEl.textContent = "—";
      if (pitchEl) pitchEl.textContent = "—";
      if (yawEl) yawEl.textContent = "—";
      return;
    }
    if (rollEl) rollEl.textContent = euler.roll.toFixed(digits);
    if (pitchEl) pitchEl.textContent = euler.pitch.toFixed(digits);
    if (yawEl) yawEl.textContent = euler.yaw.toFixed(digits);
  }

  function update(quaternion, euler) {
    if (
      !quaternion ||
      !Number.isFinite(quaternion.w) ||
      !Number.isFinite(quaternion.x) ||
      !Number.isFinite(quaternion.y) ||
      !Number.isFinite(quaternion.z) ||
      Math.hypot(quaternion.w, quaternion.x, quaternion.y, quaternion.z) < 1e-9
    ) {
      container.classList.add("is-unavailable");
      overlay.textContent = "Quaternion indisponível neste pacote.";
      overlay.style.display = "grid";
      setStatus("sem quaternion");
      setEuler(null);
      return;
    }

    container.classList.remove("is-unavailable");
    overlay.style.display = "none";
    setStatus("ativo");

    const converted = nedQuaternionToThree(quaternion);
    target.copy(converted);
    hasTarget = true;
    if (!smooth) rocket.quaternion.copy(target);

    const derived = euler || eulerFromQuaternion(quaternion);
    lastEuler = derived;
    setEuler(derived);
  }

  function clear() {
    rocket.quaternion.copy(initial);
    target.copy(initial);
    hasTarget = true;
    lastEuler = null;
    setEuler(null);
    setStatus("aguardando");
    overlay.style.display = "grid";
    overlay.textContent = "Aguardando dados de orientação (quaternion)…";
  }

  function setPaused(paused) {
    smooth = !paused;
  }

  const resize = () => {
    const width = container.clientWidth || 360;
    const height = container.clientHeight || 320;
    camera.aspect = width / height;
    camera.updateProjectionMatrix();
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    renderer.setSize(width, height, false);
  };

  if (typeof ResizeObserver === "function") {
    new ResizeObserver(resize).observe(container);
  } else {
    window.addEventListener("resize", resize);
  }

  function animate() {
    requestAnimationFrame(animate);
    if (hasTarget) {
      if (smooth) rocket.quaternion.slerp(target, 0.22);
      else rocket.quaternion.copy(target);
    }
    renderer.render(scene, camera);
  }
  animate();

  window.RocketOrientation = {
    update,
    clear,
    setPaused,
    isReady: () => true,
    getLastEuler: () => lastEuler,
  };
  window.dispatchEvent(new CustomEvent("rocket-orientation-ready"));
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", init, { once: true });
} else {
  init();
}
