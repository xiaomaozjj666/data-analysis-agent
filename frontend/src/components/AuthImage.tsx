import { useEffect, useState } from "react";
import { ApiError, fetchWithRetry } from "../utils/api";

// 受保护资源的图片加载组件：<img src="/api/..."> 无法携带自定义请求头，
// 启用 APP_ACCESS_TOKEN 时直接引用会 401 导致缩略图静默加载失败（实测复现）。
// 本组件用 fetchWithRetry（带 X-App-Token、15s 超时与 1 次瞬时自愈重试）取回
// blob 转 objectURL 渲染，组件卸载时立即中断在途请求并释放 objectURL。
interface AuthImageProps {
  /** 以 /api/ 开头的受保护资源相对路径 */
  src: string;
  alt?: string;
  className?: string;
  loading?: "lazy" | "eager";
  onError?: () => void;
}

function AuthImage({ src, alt = "", className, loading = "lazy", onError }: AuthImageProps) {
  const [objectUrl, setObjectUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let disposed = false;
    let createdUrl: string | null = null;
    setObjectUrl(null);
    setFailed(false);
    const controller = new AbortController();
    fetchWithRetry(
      src,
      { signal: controller.signal, timeoutMs: 15_000, retries: 1 },
      async (response) => {
        if (!response.ok) throw new ApiError(`HTTP ${response.status}`, response.status);
        return response.blob();
      },
    )
      .then((blob) => {
        if (disposed) return;
        createdUrl = URL.createObjectURL(blob);
        setObjectUrl(createdUrl);
      })
      .catch(() => {
        if (!disposed) {
          setFailed(true);
          onError?.();
        }
      });
    return () => {
      disposed = true;
      controller.abort();
      if (createdUrl) URL.revokeObjectURL(createdUrl);
    };
  }, [src, onError]);

  if (failed || !objectUrl) return null;
  return <img src={objectUrl} alt={alt} className={className} loading={loading} />;
}

export default AuthImage;
