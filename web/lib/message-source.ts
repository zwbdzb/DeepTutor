/**
 * 消息来源标记（用户消息 metadata 的 `client_source`）。
 *
 * 手机遥控发出的回合经桌面壳中继上送到本机后端：桌面壳桥给 `start_turn` /
 * `message` 帧打上 `client_source: "phone"`，后端把它写进落盘用户消息的
 * metadata（与 `client_submission_id` 并列，不进可重放的 request_snapshot），
 * 会话详情原样下发。旧消息没有这个字段，按普通（桌面/网页）消息处理。
 */
export const PHONE_CLIENT_SOURCE = "phone";

export function isPhoneSourcedMessage(
  message:
    | {
        role?: string;
        metadata?: Record<string, unknown> | null;
      }
    | null
    | undefined,
): boolean {
  if (!message || message.role !== "user") return false;
  return message.metadata?.client_source === PHONE_CLIENT_SOURCE;
}
