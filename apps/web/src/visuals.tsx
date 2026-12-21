import { useEffect, useMemo, useRef, useSyncExternalStore } from "react";
import { siUbuntu, siApple, siDocker, siQemu } from "simple-icons";
import {
  Box,
  Camera,
  CircleAlert,
  Maximize,
  MonitorOff,
  RefreshCw,
  Terminal,
} from "lucide-react";
import type { Machine } from "./api";
import { Library, Screen, osName, phases } from "./host";

export function Logo({ os, size = 40 }: { os: string; size?: number }) {
  if (os === "windows")
    return (
      <svg
        width={size}
        height={size}
        viewBox="0 0 24 24"
        fill="currentColor"
        aria-hidden
      >
        <path d="M1 1h10.4v10.4H1zM12.6 1H23v10.4H12.6zM1 12.6h10.4V23H1zM12.6 12.6H23V23H12.6z" />
      </svg>
    );
  const icon = {
    ubuntu: siUbuntu,
    macos: siApple,
    alpine: siDocker,
    disk: siQemu,
  }[os];
  return icon ? (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="currentColor"
      aria-hidden
    >
      <path d={icon.path} />
    </svg>
  ) : (
    <Box size={size} />
  );
}

export function Badge({ m, job }: { m: Machine; job?: string }) {
  return (
    <span className={"badge " + (job ? "booting" : m.state)}>
      <i />
      {job ?? phases[m.state] ?? "状态未知"}
    </span>
  );
}

export function Wallpaper({ os }: { os: string }) {
  return (
    <div className={"wallpaper " + os}>
      <svg viewBox="0 0 420 165" preserveAspectRatio="none" aria-hidden>
        <defs>
          <linearGradient id={"wash-" + os} x2="0.8" y2="1">
            <stop stopColor="white" stopOpacity=".6" />
            <stop offset="1" stopColor="white" stopOpacity=".04" />
          </linearGradient>
        </defs>
        {os === "windows" ? (
          <g fill="none" stroke={"url(#wash-" + os + ")"}>
            {[...Array(8)].map((_, i) => (
              <path
                key={i}
                d="M205 -45 C 444 3 146 125 448 180"
                strokeWidth="22"
                transform={"translate(" + i * 17 + " 0)"}
              />
            ))}
          </g>
        ) : (
          <g fill={"url(#wash-" + os + ")"}>
            <path d="M-15 139Q75 37 209 116T470 -50V200H-15Z" />
            <path d="M-53 196Q137 3 240 109T460 21V200H-53Z" />
            <path d="M127 180Q212 139 250 76T451 13V175Z" />
          </g>
        )}
      </svg>
      <Logo os={os} size={os === "alpine" ? 55 : 42} />
    </div>
  );
}

export function Preview({
  host,
  m,
  large = false,
}: {
  host: Library;
  m: Machine;
  large?: boolean;
}) {
  const el = useRef<HTMLDivElement>(null);
  const screen = useMemo(
    () =>
      new Screen(host.api, m.id, m.launch, large ? 1600 : 8000, host.scheduler),
    [m.id, m.launch, large, host],
  );
  const state = useSyncExternalStore(screen.subscribe, screen.getSnapshot);
  useEffect(() => {
    if (!m.screenAvailable || !el.current) return;
    let inView = false;
    const changed = () => screen.setVisible(inView && !document.hidden);
    const observer = new IntersectionObserver((entries) => {
      inView = entries[0].isIntersecting;
      changed();
    });
    observer.observe(el.current);
    document.addEventListener("visibilitychange", changed);
    return () => {
      observer.disconnect();
      document.removeEventListener("visibilitychange", changed);
      screen.setVisible(false);
    };
  }, [screen, m.screenAvailable]);
  const frame = m.screenAvailable && state.png;
  return (
    <div ref={el} className={"preview" + (large ? " large" : "")}>
      {frame ? (
        <img
          alt={m.name + " 当前画面"}
          src={"data:image/png;base64," + frame}
        />
      ) : (
        <Wallpaper os={m.os} />
      )}
      {large && !frame && (
        <div className="no-frame">
          {m.screenAvailable ? (
            <RefreshCw className="spin" />
          ) : m.graphical ? (
            <MonitorOff />
          ) : (
            <Terminal />
          )}
          {m.screenAvailable
            ? "正在读取画面"
            : m.graphical
              ? m.state === "stopped"
                ? "启动后可查看画面"
                : "当前无法查看画面"
              : "无图形界面"}{" "}
          · {osName(m.os)}
        </div>
      )}
      {m.screenAvailable && (frame || state.error) && (
        <span
          className={"live" + (state.error ? " stale" : "")}
          title={state.error ?? "只读截图"}
        >
          {state.error ? <CircleAlert size={12} /> : <i />}
          {state.error ? "刷新失败" : "实时预览"}{" "}
          {state.at &&
            new Date(state.at).toLocaleTimeString("zh-CN", { hour12: false })}
        </span>
      )}
      {large && m.screenAvailable && (
        <div className="frame-tools">
          <button
            type="button"
            title="刷新画面"
            disabled={state.loading}
            onClick={() => void screen.refresh()}
          >
            <RefreshCw size={16} />
          </button>
          <button
            type="button"
            title="保存截图"
            disabled={!state.png}
            onClick={() => state.png && void host.saveFrame(state.png)}
          >
            <Camera size={17} />
          </button>
          <button
            type="button"
            title="全屏"
            onClick={() =>
              document.fullscreenElement
                ? document.exitFullscreen()
                : el.current?.requestFullscreen()
            }
          >
            <Maximize size={16} />
          </button>
        </div>
      )}
    </div>
  );
}
