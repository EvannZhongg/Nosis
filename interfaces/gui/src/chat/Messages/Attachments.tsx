import { createContext, useContext, useEffect, useRef, useState, type ComponentPropsWithoutRef } from "react";
import type { DataMessagePartProps, FileMessagePartProps } from "@assistant-ui/react";
import { Download, FileText, X } from "lucide-react";
import { createSignedImageUrl } from "../../api";
import type { WorkspaceImageData } from "../../transcript";

export const SessionIdContext = createContext<string | undefined>(undefined);

export function isRemoteMarkdownImage(src: string | undefined): boolean {
  return Boolean(src && /^https?:\/\//i.test(src));
}

export function FileAttachmentPart({ data, filename, mimeType }: FileMessagePartProps) {
  return <a className="message-file" href={data} download={filename} title={mimeType}>
    <FileText size={18} />
    <span>{filename || "附件"}</span>
  </a>;
}

function WorkspaceImage({ path, sessionId, alt, className, onPreview, ...props }: {
  path: string;
  sessionId?: string;
  onPreview?: () => void;
} & Omit<ComponentPropsWithoutRef<"img">, "src">) {
  const [url, setUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    setUrl(null);
    setFailed(false);
    void createSignedImageUrl(path, sessionId, controller.signal)
      .then(setUrl)
      .catch((error: unknown) => {
        if (!(error instanceof DOMException && error.name === "AbortError")) setFailed(true);
      });
    return () => controller.abort();
  }, [path, sessionId]);

  if (failed) return <span className="message-image-status">图片无法加载</span>;
  if (!url) return <span className="message-image-status">图片加载中…</span>;
  const image = <img {...props} className={["message-image", className].filter(Boolean).join(" ")} src={url} alt={alt || "图片"} onError={() => setFailed(true)} />;
  return onPreview
    ? <button type="button" className="message-image-preview" onClick={onPreview} aria-label={`查看 ${alt || "图片"}`}>{image}</button>
    : image;
}

export function WorkspaceImagePart({ data, thumbnail }: DataMessagePartProps<WorkspaceImageData> & { thumbnail?: boolean }) {
  const { path, filename, sessionId } = data;
  const [downloading, setDownloading] = useState(false);
  const [downloadFailed, setDownloadFailed] = useState(false);
  const [previewing, setPreviewing] = useState(false);
  const previewRef = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    if (previewing) previewRef.current?.showModal();
  }, [previewing]);

  async function download() {
    setDownloading(true);
    setDownloadFailed(false);
    try {
      const url = await createSignedImageUrl(path, sessionId ?? undefined);
      const link = document.createElement("a");
      link.href = url;
      link.download = filename;
      document.body.append(link);
      link.click();
      link.remove();
    } catch {
      setDownloadFailed(true);
    } finally {
      setDownloading(false);
    }
  }

  return <><span className="message-image-attachment">
    <span className="message-image-frame">
      <WorkspaceImage path={path} sessionId={sessionId ?? undefined} alt={filename || "图片"} onPreview={thumbnail ? () => setPreviewing(true) : undefined} />
      <button type="button" className="message-image-download" aria-label={downloading ? "下载中…" : "下载图片"} title={downloading ? "下载中…" : "下载图片"} aria-busy={downloading} disabled={downloading} onClick={() => void download()}>
        <Download size={14} aria-hidden="true" />
      </button>
    </span>
    {thumbnail && <span className="message-image-filename" title={filename}>{filename}</span>}
    {downloadFailed && <span className="message-image-status" role="alert">图片下载失败</span>}
  </span>
    {previewing && <dialog ref={previewRef} className="image-preview-dialog" aria-label={`图片预览：${filename}`} onCancel={() => setPreviewing(false)} onClose={() => setPreviewing(false)} onClick={(event) => {
      if (event.target === event.currentTarget) event.currentTarget.close();
    }}>
      <div className="image-preview-header"><span>{filename}</span><button type="button" aria-label="关闭图片预览" onClick={() => previewRef.current?.close()}><X size={20} /></button></div>
      <WorkspaceImage path={path} sessionId={sessionId ?? undefined} alt={filename || "图片"} />
    </dialog>}
  </>;
}

export function MarkdownImage({ node: _node, src, alt, ...props }: ComponentPropsWithoutRef<"img"> & { node?: unknown }) {
  const sessionId = useContext(SessionIdContext);
  if (!src) return null;
  if (isRemoteMarkdownImage(src)) return <img {...props} src={src} alt={alt ?? ""} />;
  return <WorkspaceImage {...props} path={src} sessionId={sessionId} alt={alt ?? "图片"} />;
}

export function PendingAttachment({ file, onRemove }: { file: File; onRemove: () => void }) {
  const [url, setUrl] = useState("");
  const image = file.type.startsWith("image/");

  useEffect(() => {
    if (!image) return;
    const next = URL.createObjectURL(file);
    setUrl(next);
    return () => URL.revokeObjectURL(next);
  }, [file, image]);

  return <span className={`attachment-chip ${image ? "image" : "file"}`}>
    {image
      ? <img src={url} alt={file.name} />
      : <><FileText size={20} /><span><strong>{file.name}</strong><small>{formatFileSize(file.size)}</small></span></>}
    <button type="button" aria-label={`移除 ${file.name}`} onClick={onRemove}><X size={12} /></button>
  </span>;
}

function formatFileSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}
