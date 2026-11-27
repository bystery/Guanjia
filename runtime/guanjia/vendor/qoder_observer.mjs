import { renameSync, unlinkSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';

function writeAtomic(file, data) {
  const temporary = file + '.' + process.pid + '.tmp';
  try {
    writeFileSync(temporary, data);
    renameSync(temporary, file);
  } catch {
    // Losing the observer (state or reply file) does not establish a failed native task.
  } finally {
    try { unlinkSync(temporary); } catch {}
  }
}

function assistantText(message) {
  const content = message?.content;
  if (typeof content === 'string') return content;
  if (!Array.isArray(content)) return '';
  return content
    .filter(block => block?.type === 'text' && typeof block.text === 'string')
    .map(block => block.text)
    .join('');
}

export function observeQoder(file) {
  let native = null;
  let project = null;
  // 同一 message.id 的 thinking/tool_use/text 分帧到达、文本块整段给出：按 id
  // 覆盖（后到的更完整），首见顺序即对话顺序，最后一帧可能是最终答复。
  const order = [];
  const texts = new Map();
  let anonymous = 0;
  const replyFile = file ? join(dirname(file), 'native-reply.txt') : null;
  return event => {
    if (!file) return;
    native = event.session_id || native;
    if (event.type === 'system' && event.subtype === 'init') project = event.cwd || project;
    if (event.type === 'assistant' && event.message) {
      const text = assistantText(event.message);
      if (text) {
        const key = event.message.id || `assistant-${++anonymous}`;
        if (!texts.has(key)) order.push(key);
        texts.set(key, text);
        if (replyFile) writeAtomic(replyFile, order.map(id => texts.get(id)).filter(Boolean).join('\n'));
      }
    }
    const state = event.type === 'result'
      ? (event.is_error ? 'unknown' : 'completed') : 'running';
    writeAtomic(file, JSON.stringify({ state, nativeSessionId: native,
      projectPath: project, updatedAt: Date.now() / 1000 }));
  };
}

export function qoderReceipt(adapter) {
  const init = adapter.nativeInit;
  const result = adapter.nativeResult;
  const streamText = typeof adapter.getPartialReply === 'function' ? (adapter.getPartialReply() || '') : '';
  const finalText = typeof result?.result === 'string' ? result.result : '';
  const replyText = finalText || streamText;
  // 原生 result 事件已确认、且终态回复非空才算完整；来源可为 result 正文或
  // SDK 在 result 无正文时回落的流式累计（不能因无 result.result 就误判残缺）。
  const complete = !!result && result.is_error !== true && !!replyText.trim();
  const fields = {
    nativeInit: init ? Object.fromEntries(['cwd', 'model', 'session_id', 'permissionMode']
      .map(key => [key, init[key]])) : null,
    effectiveConfig: { modelId: init?.model || null, permissionMode: init?.permissionMode || null,
      reasoningRequested: adapter.effortLevel || 'product_default',
      reasoningInjected: adapter.effortLevel || null,
      contextWindowRequested: adapter.contextWindow || null,
      contextWindowReadBack: result?.context_window?.context_window_size ?? init?.contextWindow ?? null,
      thoughtLevelReadBack: typeof init?.reasoningEffort === 'string' ? init.reasoningEffort : null },
    replyComplete: complete,
    replySource: complete ? (finalText ? 'result' : 'stream') : streamText ? 'stream' : 'none',
    partialReply: !complete && !!streamText,
    streamChars: typeof streamText === 'string' ? streamText.length : 0,
  };
  if (result?.error_code === 118 || result?.error_code === '118') {
    fields.accepted = false;
    fields.error_code = 118;
    fields.error = '原生额度门拒绝';
    fields.quotaObserved = true;
    if (!adapter.hasGeneratedOutput && !adapter.hasToolUse) {
      fields.requestAccepted = false;
      fields.dispatchState = 'not_sent';
    }
    else fields.dispatchState = 'unknown';
  }
  return fields;
}
