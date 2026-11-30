import { dispatchSSEEvent, type SSEEventHandlers } from "./sse-events";

// SSE 事件 data 字段：服务端推送的 JSON 对象，结构因 event 而异。
// 解析阶段仍用宽泛的 Record；具体形状由 SSEEventPayload 在分发时赋予，
// 因此各 handler 不再需要自行 `as` 断言。
type SSEData = Record<string, any>;

interface ConsumeSSEStreamOptions {
  onChunk?: () => void;
  onEvent?: (event: string) => void;
  onDone?: () => void;
  signal?: AbortSignal;
  onError?: (err: unknown) => void;
}

// 安全解析 SSE 事件的 data 字段。服务端偶尔会推送畸形 JSON（如被代理截断、
// chunked 编码错误），若直接 JSON.parse 抛 SyntaxError 会中断整个 SSE 流，
// 导致后续事件全部丢失、分析卡死。这里包一层 try/catch，解析失败时跳过该
// 事件并 console.warn 记录原始文本供调试，保证流的健壮性。
function parseSSEData(dataText: string): SSEData | null {
  try {
    return JSON.parse(dataText);
  } catch (err) {
    console.warn("SSE 事件 JSON 解析失败，已跳过该事件：", err, dataText?.slice(0, 200));
    return null;
  }
}

// SSE 事件流读取器：统一处理 response.body 的流式读取、buffer 拆分、
// event/data 提取和 JSON 解析。消除 startAnalysis 和 startFollowUp 中
// 重复的 SSE 解析逻辑（buffer 拆分、行过滤、event/data 提取、parseSSEData
// 调用），调用方只需提供事件名到处理函数的映射。
//
// 解析规则（与原 startAnalysis/startFollowUp 一致）：
//   - 按 "\n\n" 拆分事件块，最后一块留作 buffer 等待下次拼接
//   - 过滤空行和 ":" 开头的 SSE 注释行（如 ": keep-alive"）
//   - event 行：slice(6).trim()  （"event:" 长 6 字符）
//   - data 行：slice(5).trim()   （"data:" 长 5 字符）
//   - 跳过无 event 或无 data 的块
//   - 通过 parseSSEData 安全解析 JSON，解析失败则跳过该事件
//
// 事件分发：统一交给 dispatchSSEEvent，它按 event 名把类型安全的 data 交给
// handlers 中对应的 handler；无对应 handler 则忽略。事件名常量与 data 负载形状
// 的单一事实来源见 sse-events.ts。跨事件状态（如 startAnalysis 的
// completedPayload）由调用方通过闭包维护。
async function consumeSSEStream(
  response: Response,
  handlers: SSEEventHandlers,
  options: ConsumeSSEStreamOptions = {},
): Promise<void> {
  const reader = response.body?.getReader();
  if (!reader) return;
  const decoder = new TextDecoder();
  let buffer = "";
  // 连续解析失败计数：偶发畸形帧跳过即可，但连续多帧都解不出说明
  // 流已损坏（如代理篡改响应），继续静默丢弃会让用户永久等待，
  // 主动报错让上层走断线恢复流程。
  let parseFailures = 0;
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (!done && options.onChunk) options.onChunk();
      buffer += decoder.decode(value || new Uint8Array(), { stream: !done });
      // 兼容反向代理/网关发出的 CRLF（\r\n\r\n）分隔符；在累加后的 buffer 上归一化，
      // 即使 \r 与 \n 落在相邻 chunk 边界也能正确拆块。
      buffer = buffer.replace(/\r\n/g, "\n");
      const blocks = buffer.split("\n\n");
      buffer = blocks.pop() || "";
      for (const block of blocks) {
        // 过滤空行和 SSE 注释行（": keep-alive"），避免被当作无 event 的块。
        const lines = block
          .split("\n")
          .map((line) => line.replace(/\r$/, ""))
          .filter((line) => line.length > 0 && !line.startsWith(":"));
        const event = lines.find((line) => line.startsWith("event:"))?.slice(6).trim();
        const dataText = lines.find((line) => line.startsWith("data:"))?.slice(5).trim();
        if (!event || !dataText) continue;
        if (options.onEvent) options.onEvent(event);
        const data = parseSSEData(dataText);
        if (!data) {
          parseFailures += 1;
          if (parseFailures >= 3) {
            throw new Error("服务端推送的数据连续无法解析，连接可能已损坏，请重试。");
          }
          continue;
        }
        parseFailures = 0;
        dispatchSSEEvent(event, data, handlers);
      }
      if (done) break;
    }
    if (options.onDone) options.onDone();
  } catch (err) {
    const error = err as Error;
    if (error.name === "AbortError" && options.signal?.aborted) return;
    if (options.onError) options.onError(err);
    else throw err;
  } finally {
    try { reader.releaseLock(); } catch { /* noop */ }
  }
}

export { parseSSEData, consumeSSEStream };
