/**
 * サーバーの管理（Myao Control）
 *
 * 仕様:
 * - 登録したサーバーの一覧（状態、ポート、起動スクリプト）を3秒ごとに更新する
 * - 「全部を起動」「全部を止める」と、サーバーごとの「起動」「停止」「再起動」「開く」「ログ」
 * - ログは最後の300行を表示し、開いている間は3秒ごとに更新する。エラーらしい行に色を付ける
 * - 落ちたサーバーは「エラー」と表示するだけで、自動では起こし直さない（バックエンドの仕様）
 * - 起動・停止の待ち時間は行ごとに表示し、画面全体は止めない（パッチの操作と並べて使える）
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { ExternalLink, FileText, LoaderCircle, Play, RotateCw, Server, Square } from "lucide-react";
import { api } from "../api";
import type { ServerLog, ServerState, ServerStatus } from "../types";
import { EmptyState } from "./common";

const POLL_MS = 3000;
const ERROR_LINE = /error|exception|traceback|failed|fatal|エラー|失敗|見つかりません/i;

const STATE_LABEL: Record<ServerState, string> = {
  running: "動いている",
  starting: "起動中",
  stopped: "止まっている",
  error: "エラー",
  unavailable: "使えない",
};

export function ServersPanel(props: { onError: (message: string) => void; onNotice: (message: string) => void }) {
  const { onError, onNotice } = props;
  const [servers, setServers] = useState<ServerStatus[]>([]);
  const [pending, setPending] = useState<Record<string, string>>({});
  const [allBusy, setAllBusy] = useState("");
  const [logFor, setLogFor] = useState("");
  const [log, setLog] = useState<ServerLog | null>(null);
  const logBox = useRef<HTMLPreElement>(null);

  const refresh = useCallback(async () => {
    try {
      const value = await api<{ servers: ServerStatus[] }>("/api/servers");
      setServers(value.servers);
    } catch {
      // 一覧の定期更新の失敗は知らせない（次の更新で直る）
    }
  }, []);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => void refresh(), POLL_MS);
    return () => window.clearInterval(timer);
  }, [refresh]);

  const loadLog = useCallback(async (serverId: string) => {
    try {
      setLog(await api<ServerLog>(`/api/servers/${encodeURIComponent(serverId)}/log?lines=300`));
    } catch (reason) {
      setLog({ server_id: serverId, lines: [reason instanceof Error ? reason.message : String(reason)], path: "" });
    }
  }, []);

  useEffect(() => {
    if (!logFor) return;
    void loadLog(logFor);
    const timer = window.setInterval(() => void loadLog(logFor), POLL_MS);
    return () => window.clearInterval(timer);
  }, [logFor, loadLog]);

  useEffect(() => {
    if (logBox.current) logBox.current.scrollTop = logBox.current.scrollHeight;
  }, [log]);

  const act = async (server: ServerStatus, action: "start" | "stop" | "restart", label: string) => {
    setPending((current) => ({ ...current, [server.server_id]: label }));
    try {
      await api<ServerStatus>(`/api/servers/${encodeURIComponent(server.server_id)}/${action}`, { method: "POST" });
      if (action !== "stop") setLogFor(server.server_id);
    } catch (reason) {
      onError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setPending((current) => {
        const next = { ...current };
        delete next[server.server_id];
        return next;
      });
      await refresh();
    }
  };

  const actAll = async (action: "start-all" | "stop-all", label: string) => {
    setAllBusy(label);
    try {
      const value = await api<{ servers: ServerStatus[] }>(`/api/servers/${action}`, { method: "POST" });
      setServers(value.servers);
      const failed = value.servers.filter((item) => item.state === "error");
      if (failed.length) onError(failed.map((item) => `${item.display_name}: ${item.message}`).join("\n"));
      else onNotice(action === "start-all" ? "使えるサーバーを全部起動しました（起動中のものは数十秒かかります）" : "全部のサーバーを止めました");
    } catch (reason) {
      onError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setAllBusy("");
      await refresh();
    }
  };

  const counts = servers.reduce<Record<string, number>>((sum, item) => ({ ...sum, [item.state]: (sum[item.state] ?? 0) + 1 }), {});
  const logServer = servers.find((item) => item.server_id === logFor);

  return <section className="panel servers-panel">
    <div className="panel-heading">
      <div>
        <p className="step">SERVERS</p>
        <h2>サーバー</h2>
        <p className="servers-summary">
          動いている {counts.running ?? 0} · 起動中 {counts.starting ?? 0} · 止まっている {counts.stopped ?? 0}
          {counts.error ? <strong> · エラー {counts.error}</strong> : null}
        </p>
      </div>
      <div className="button-row">
        <button className="button primary" disabled={Boolean(allBusy)} onClick={() => void actAll("start-all", "起動中")}>
          {allBusy === "起動中" ? <LoaderCircle className="spin" size={16}/> : <Play size={16}/>}全部を起動
        </button>
        <button className="button" disabled={Boolean(allBusy)} onClick={() => void actAll("stop-all", "停止中")}>
          {allBusy === "停止中" ? <LoaderCircle className="spin" size={16}/> : <Square size={16}/>}全部を止める
        </button>
      </div>
    </div>
    <div className="server-list">
      {servers.map((server) => {
        const busy = pending[server.server_id];
        const usable = server.state !== "unavailable";
        const live = server.state === "running" || server.state === "starting";
        return <div className={`server-row ${server.state}`} key={server.server_id}>
          <span className={`server-dot ${server.state}`} title={STATE_LABEL[server.state]}/>
          <span className="server-name">
            <strong>{server.display_name}</strong>
            <small>:{server.port}{server.script ? ` · ${server.script}` : ""}</small>
            {server.message && <em>{server.message}</em>}
          </span>
          <span className={`server-state ${server.state}`}>{busy ? <><LoaderCircle className="spin" size={13}/>{busy}</> : STATE_LABEL[server.state]}</span>
          <span className="server-actions">
            {!live && <button className="text-action-button" disabled={!usable || Boolean(busy)} onClick={() => void act(server, "start", "起動中")}><Play size={14}/>起動</button>}
            {live && <button className="text-action-button" disabled={Boolean(busy)} onClick={() => void act(server, "stop", "停止中")}><Square size={14}/>停止</button>}
            {live && <button className="text-action-button" disabled={!usable || Boolean(busy)} onClick={() => void act(server, "restart", "再起動中")}><RotateCw size={14}/>再起動</button>}
            <a className={`text-action-button ${server.state === "running" ? "" : "disabled"}`} href={server.url} target="_blank" rel="noreferrer"><ExternalLink size={14}/>開く</a>
            <button className={`text-action-button ${logFor === server.server_id ? "active" : ""}`} disabled={!server.has_log} onClick={() => setLogFor(logFor === server.server_id ? "" : server.server_id)}><FileText size={14}/>ログ</button>
          </span>
        </div>;
      })}
      {!servers.length && <EmptyState icon={<Server/>} title="サーバーがありません" text="設定ファイルの servers で登録します"/>}
    </div>
    {logFor && <div className="server-log">
      <div className="server-log-heading"><strong>{logServer?.display_name ?? logFor} のログ</strong><small>{log?.path}</small></div>
      <pre ref={logBox}>{(log?.lines ?? []).map((line, index) => <span key={index} className={ERROR_LINE.test(line) ? "log-error" : undefined}>{line}{"\n"}</span>)}</pre>
    </div>}
  </section>;
}
