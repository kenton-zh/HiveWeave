/**
 * Office Scene — Architecture Boundary
 * =====================================
 * This module defines the interfaces that separate the Office scene into
 * three distinct layers:
 *
 *   Layer 1 — React Host (OfficeView.tsx)
 *     Reads Zustand store, feeds `SceneSnapshot` into the PixiJS host.
 *     Knows NOTHING about rendering.
 *
 *   Layer 2 — PixiJS Scene (OfficeScene.ts)
 *     Owns the PIXI.Application, scene graph, and render loop.
 *     Receives `SceneSnapshot` → synchronises actors & environment.
 *     Knows NOTHING about React or Zustand.
 *
 *   Layer 3 — Agent Actor + State Machine (OfficeActor.ts, state-machine.ts)
 *     Each agent character owns its FSM. The scene calls `setTargetState()`
 *     and `update(delta)` — the actor handles visual interpolation & animation.
 *
 * ── Asset Manifest ─────────────────────────────────────────────────
 *
 * All visual assets are enumerated here. Currently rendered procedurally
 * via PIXI.Graphics primitives, but the manifest defines the target
 * sprite/texture API so that a future spritesheet pipeline can drop in.
 */

// ── Agent Identity (mirrors backend agent shape) ──────────────────

export interface OfficeAgent {
  id: string;
  name: string;
  role: string;
  status: string;
  children?: OfficeAgent[];
}

// ── Agent Visual State Machine ────────────────────────────────────

export type AgentVisualState =
  | "idle"         // Standing at desk, subtle idle animation
  | "working"      // Working at desk (processing=true), bobbing
  | "walking"      // Moving between desk ↔ common area
  | "talking"      // Gathered in common area, speech bubble visible
  | "alert";       // User ping notification, bubble + pulse

// ── Desk Assignment ───────────────────────────────────────────────

export type DeskRole = "lead" | "build" | "review";

export interface DeskSlot {
  id: string;
  x: number;
  y: number;
  role: DeskRole;
}

// ── Scene Layer Order (bottom → top) ──────────────────────────────

export const SCENE_LAYERS = [
  "floor",       // Tiles, walls, background
  "furniture",   // Desks, plants, vending, sofa, whiteboard
  "actors",      // Agent characters (sorted by y for depth)
  "ui",          // HUD overlay
] as const;

// ── Scene Snapshot (React → PixiJS bridge) ────────────────────────

export interface SceneSnapshot {
  agents: OfficeAgent[];
  processingIds: Set<string>;
  communicatingIds: Set<string>;
  selectedAgentId: string | null;
  userPingIds: Set<string>;
  /**
   * 当前项目显示名 —— 渲染在前台柜台招牌上（弧面弯曲，见 frontSign.ts）。
   * null/空串时回退品牌名。仅当值变化时触发重绘（避免每帧重算 canvas）。
   */
  projectName: string | null;
}

// ── Interaction Events (PixiJS → React bridge) ────────────────────

export interface OfficeInteraction {
  type: "select-agent";
  agentId: string;
}

export type OfficeInteractionHandler = (event: OfficeInteraction) => void;
