import { Constants, ContentTypes } from 'librechat-data-provider';
import type {
  NativeGeneration,
  TMessage,
  TSteerAppliedEvent,
  TAttachment,
} from 'librechat-data-provider';

/** Build a live projection using the server's identities, never a guessed
 * assistant ID. Replaying a journal starts with empty assistant content. */
export function nativeMessages(
  generation: NativeGeneration,
  history: TMessage[],
  optimistic?: TMessage,
): TMessage[] {
  const { conversationId, userMessageId, responseMessageId } = generation;
  const response: TMessage = {
    conversationId,
    messageId: responseMessageId,
    parentMessageId: userMessageId,
    isCreatedByUser: false,
    sender: 'Assistant',
    text: '',
    content: [],
  };
  if (generation.manualCompaction) {
    const anchor = history.find(
      (message) => message.messageId === userMessageId && message.conversationId === conversationId,
    );
    if (!anchor) throw new Error('Native compaction anchor is missing');
    return [...history.filter((message) => message.messageId !== responseMessageId), response];
  }
  const user = history.find((message) => message.messageId === userMessageId) ?? optimistic;
  if (!user) throw new Error('Native generation user message is missing');
  if (user.messageId !== userMessageId) throw new Error('Native user message identity mismatch');
  const canonicalUser = {
    ...user,
    conversationId,
    parentMessageId: user.parentMessageId ?? Constants.NO_PARENT,
    isCreatedByUser: true,
  };
  return [
    ...history.filter(
      (message) =>
        message.messageId !== userMessageId &&
        message.messageId !== responseMessageId &&
        message.messageId !== userMessageId + '_',
    ),
    canonicalUser,
    response,
  ];
}

/** Apply only foreground deltas belonging to this exact response. Native
 * journal frames use response IDs directly, not upstream run-step indexes. */
export function nativeDelta(
  generation: NativeGeneration,
  messages: TMessage[],
  frame: Record<string, unknown>,
): TMessage[] {
  if (frame.event === 'on_native_tool_lifecycle') {
    const data = frame.data as Record<string, unknown> | undefined;
    if (
      !data ||
      data.conversationId !== generation.conversationId ||
      data.responseMessageId !== generation.responseMessageId ||
      typeof data.stepId !== 'string' ||
      !data.stepId ||
      typeof data.toolCallId !== 'string' ||
      !data.toolCallId ||
      typeof data.name !== 'string' ||
      !data.name ||
      typeof data.settled !== 'boolean' ||
      ('failed' in data && (!data.settled || typeof data.failed !== 'boolean'))
    )
      return messages;
    const { stepId, toolCallId, name, settled } = data;
    return messages.map((message) => {
      if (message.messageId !== generation.responseMessageId) return message;
      const content = [...(message.content ?? [])];
      const index = content.findIndex(
        (part) => part.type === ContentTypes.TOOL_CALL && part.tool_call.nativeStepId === stepId,
      );
      if (index >= 0) {
        const part = content[index];
        if (
          !settled ||
          part.type !== ContentTypes.TOOL_CALL ||
          part.tool_call.type !== 'function' ||
          part.tool_call.progress === 1 ||
          part.tool_call.id !== toolCallId ||
          part.tool_call.function.name !== name
        )
          return message;
        content[index] = {
          ...part,
          tool_call: {
            ...part.tool_call,
            progress: 1,
            ...(typeof data.failed === 'boolean' && {
              runStepStatus: data.failed ? 'failed' : 'completed',
            }),
          },
        };
      } else {
        if (settled) return message;
        content.push({
          type: ContentTypes.TOOL_CALL,
          tool_call: {
            type: 'function',
            id: toolCallId,
            nativeStepId: stepId,
            function: { name, arguments: '', output: null },
            progress: 0.1,
          },
        });
      }
      return { ...message, content };
    });
  }
  if (frame.event === 'attachment') {
    const data = frame.data as (TAttachment & { file_id?: string }) | undefined;
    // Native publication has an owner-checked durable file link. Memory
    // artifacts are a separate event shape and must not become file cards.
    if (
      !data ||
      data.conversationId !== generation.conversationId ||
      data.messageId !== generation.responseMessageId ||
      typeof data.toolCallId !== 'string' ||
      !data.toolCallId ||
      (data.stepId != null && (typeof data.stepId !== 'string' || !data.stepId)) ||
      typeof data.file_id !== 'string' ||
      !data.file_id ||
      typeof data.filename !== 'string' ||
      data.filepath !== '/api/ui/chat/files/download/' + data.file_id
    )
      return messages;
    return messages.map((message) => {
      if (message.messageId !== generation.responseMessageId) return message;
      const attachments = [...(message.attachments ?? [])];
      const index = attachments.findIndex(
        (item) =>
          'file_id' in item && item.file_id === data.file_id && item.toolCallId === data.toolCallId,
      );
      if (index < 0) attachments.push(data);
      else attachments[index] = data;
      return { ...message, attachments };
    });
  }
  if (frame.event === 'on_steer_applied') {
    const event = frame.data as TSteerAppliedEvent | undefined;
    if (
      !event ||
      event.conversationId !== generation.conversationId ||
      event.responseMessageId !== generation.responseMessageId ||
      typeof event.steerId !== 'string' ||
      event.part?.type !== ContentTypes.STEER ||
      typeof event.part.steer !== 'string'
    )
      return messages;
    return messages.map((message) => {
      if (
        message.messageId !== generation.responseMessageId ||
        message.content?.some(
          (part) => part.type === ContentTypes.STEER && part.steerId === event.steerId,
        )
      )
        return message;
      return {
        ...message,
        content: [...(message.content ?? []), { ...event.part, steerId: event.steerId }],
      };
    });
  }
  const type =
    frame.event === 'on_message_delta'
      ? ContentTypes.TEXT
      : frame.event === 'on_reasoning_delta'
        ? ContentTypes.THINK
        : null;
  if (type == null) return messages;
  const data = frame.data as
    | { id?: unknown; delta?: { content?: Record<string, unknown> } }
    | undefined;
  const part = data?.delta?.content;
  const chunk = part?.[type];
  if (
    data?.id !== generation.responseMessageId ||
    part?.type !== type ||
    typeof chunk !== 'string' ||
    !chunk
  )
    return messages;
  return messages.map((message) => {
    if (message.messageId !== generation.responseMessageId) return message;
    const content = [...(message.content ?? [])];
    const last = content[content.length - 1];
    if (type === ContentTypes.TEXT) {
      if (last?.type === ContentTypes.TEXT && typeof last.text === 'string') {
        content[content.length - 1] = { ...last, text: last.text + chunk };
      } else {
        content.push({ type, text: chunk, phase: 'final_answer' });
      }
      return { ...message, text: message.text + chunk, content };
    }
    if (last?.type === ContentTypes.THINK && typeof last.think === 'string') {
      content[content.length - 1] = { ...last, think: last.think + chunk };
    } else {
      content.push({ type, think: chunk });
    }
    return { ...message, content };
  });
}
