part of 'chat_screen.dart';

// 消息气泡与内嵌 mini timeline 组件。
String _formatBubbleTimeText(String rawText) {
  final raw = rawText.trim();
  if (raw.isEmpty) return '';

  DateTime? parsed;
  final numeric = int.tryParse(raw);
  if (numeric != null && numeric > 0) {
    final millis = numeric <= 9999999999 ? numeric * 1000 : numeric;
    parsed = DateTime.fromMillisecondsSinceEpoch(millis);
  } else {
    parsed = DateTime.tryParse(raw)?.toLocal();
  }
  if (parsed == null) return raw;

  final now = DateTime.now();
  final sameDay = now.year == parsed.year &&
      now.month == parsed.month &&
      now.day == parsed.day;
  final hour = parsed.hour.toString().padLeft(2, '0');
  final minute = parsed.minute.toString().padLeft(2, '0');
  if (sameDay) return '$hour:$minute';
  return '${parsed.month}/${parsed.day} $hour:$minute';
}

// Long model answers use the existing native text widgets; only fenced code
// receives a scrollable monospace surface, never an HTML or WebView renderer.
class _ChatRichBody extends StatelessWidget {
  const _ChatRichBody({
    required this.text,
    required this.style,
    required this.codeBackground,
    this.formatProse = false,
  });

  final String text;
  final TextStyle style;
  final Color codeBackground;
  final bool formatProse;

  static final RegExp _fencedCode = RegExp(r'```[^\r\n`]*\r?\n([\s\S]*?)```');

  Widget _prose(String value) {
    if (!formatProse) return Text(value, style: style);
    final spans = <TextSpan>[];
    final bold = RegExp(r'\*\*([^*\n]+)\*\*');
    for (final line in value.split('\n').asMap().entries) {
      final raw = line.value;
      final heading = RegExp(r'^(#{1,6})\s+(.+)$').firstMatch(raw);
      final bullet = RegExp(r'^(\s*)[-*+]\s+(.+)$').firstMatch(raw);
      final content = heading?.group(2) ??
          (bullet == null ? raw : '• ${bullet.group(2) ?? ''}');
      if (line.key != 0) spans.add(const TextSpan(text: '\n'));
      final lineStyle = heading == null ? style :
          style.copyWith(fontWeight: FontWeight.w600, fontSize: (style.fontSize ?? 15) + (heading.group(1)!.length <= 2 ? 3 : 1));
      var offset = 0;
      for (final match in bold.allMatches(content)) {
        if (match.start > offset) spans.add(TextSpan(text: content.substring(offset, match.start), style: lineStyle));
        spans.add(TextSpan(text: match.group(1), style: lineStyle.copyWith(fontWeight: FontWeight.w600)));
        offset = match.end;
      }
      if (offset < content.length) spans.add(TextSpan(text: content.substring(offset), style: lineStyle));
    }
    return Text.rich(TextSpan(children: spans), style: style);
  }

  @override
  Widget build(BuildContext context) {
    final matches = _fencedCode.allMatches(text).toList();
    if (matches.isEmpty) return _prose(text);

    final blocks = <Widget>[];
    var cursor = 0;
    for (final match in matches) {
      if (match.start > cursor) {
        blocks.add(_prose(text.substring(cursor, match.start)));
      }
      final source = match.group(1) ?? '';
      blocks.add(
        Container(
          constraints: BoxConstraints(
            maxWidth: min(520.0, MediaQuery.sizeOf(context).width * 0.76),
          ),
          margin: const EdgeInsets.symmetric(vertical: 6),
          padding: const EdgeInsets.all(XcagiSpacing.md),
          decoration: BoxDecoration(
            color: codeBackground,
            borderRadius: BorderRadius.circular(XcagiShapeTokens.medium),
          ),
          child: SingleChildScrollView(
            scrollDirection: Axis.horizontal,
            child: SelectableText(
              source,
              style: style.copyWith(
                fontFamily: 'monospace',
                fontSize: 13,
                height: 1.5,
              ),
            ),
          ),
        ),
      );
      cursor = match.end;
    }
    if (cursor < text.length) {
      blocks.add(_prose(text.substring(cursor)));
    }
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      mainAxisSize: MainAxisSize.min,
      children: blocks,
    );
  }
}

class MessageBubble extends StatelessWidget {
  const MessageBubble({
    super.key,
    required this.message,
    required this.conversation,
    required this.showAvatar,
    required this.userAvatarUrl,
    required this.aiAvatarUrl,
    required this.aiContentDescription,
    required this.hasEmployeeProfile,
    required this.onReply,
    required this.onDelete,
    this.onResend,
    this.feedback,
    this.relayProgress,
    this.cancellingRelay = false,
    this.onCancelRelay,
    this.toolCalls = const <Map<String, Object?>>[],
    this.onShowTimeline,
    this.onOpenOriginalTask,
  });

  final ChatMessage message;
  final Widget? feedback;
  final ConversationItem conversation;
  final bool showAvatar;
  final String userAvatarUrl;
  final String? aiAvatarUrl;
  final String aiContentDescription;
  final bool hasEmployeeProfile;
  final VoidCallback onReply;
  final VoidCallback onDelete;
  final VoidCallback? onResend;
  final RelayTaskProgress? relayProgress;
  final bool cancellingRelay;
  final VoidCallback? onCancelRelay;
  final List<Map<String, Object?>> toolCalls;
  final VoidCallback? onShowTimeline;
  final VoidCallback? onOpenOriginalTask;

  @override
  Widget build(BuildContext context) {
    final colors = AppTheme.colors(context);
    if (message.role == ChatRole.system) {
      return Padding(
        padding: const EdgeInsets.symmetric(vertical: 8),
        child: Center(
          child: Text(
            message.body,
            style: TextStyle(color: colors.textSecondary, fontSize: 12),
          ),
        ),
      );
    }

    final isUser = message.role == ChatRole.user;
    final core = _isCoreAssistantChat(conversation);
    final openReply = !isUser && core;
    final fallback = isUser
        ? AppAvatarFallback.user
        : chatAvatarFallback(
            conversationId: conversation.id,
            hasEmployeeProfile: hasEmployeeProfile,
          );
    final fixedAssistantAvatar = conversation.type.usesPinnedAvatar;
    final avatar = AppAvatar(
      imageSource: isUser
          ? userAvatarUrl
          : fixedAssistantAvatar
              ? null
              : aiAvatarUrl,
      fallback: fallback,
      size: MessageAvatarLayout.bubbleAvatarSize,
      borderRadius: MessageAvatarLayout.bubbleAvatarRadius,
      contentDescription: isUser ? '我' : aiContentDescription,
    );
    final bubbleColor = isUser
        ? core ? colors.brandContainer : colors.chatUserBubble
        : openReply
            ? Colors.transparent
            : colors.surface;
    final textColor = isUser && !core ? colors.chatUserBubbleText : colors.textPrimary;
    final bodyStyle = TextStyle(color: textColor, fontSize: core ? 16 : 15, height: 1.6, letterSpacing: 0);
    final visibleBody = message.status == ChatDeliveryStatus.sending
        ? '${message.body}\u200B▌'
        : message.body;
    final quote = message.quote?.trim() ?? '';
    final timeText = _formatBubbleTimeText(message.timeText);
    final completed = openReply && message.status == ChatDeliveryStatus.sent && message.body.isNotEmpty;
    final needsReceipt = !message.terminalFailure &&
        (message.status == ChatDeliveryStatus.pending || message.status == ChatDeliveryStatus.failed);
    final avatarSlot = SizedBox(
      width: MessageAvatarLayout.bubbleAvatarReservedWidth,
      child: showAvatar ? Align(alignment: isUser ? Alignment.centerRight : Alignment.centerLeft, child: avatar) : null,
    );

    return Padding(
      padding: EdgeInsets.only(
        top: showAvatar
            ? MessageAvatarLayout.bubbleTopPaddingWithAvatar
            : MessageAvatarLayout.bubbleTopPaddingWithoutAvatar,
        bottom: MessageAvatarLayout.bubbleTopPaddingWithoutAvatar,
        left: core ? 6 : 0,
        right: core ? 6 : 0,
      ),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        mainAxisAlignment:
            isUser ? MainAxisAlignment.end : MainAxisAlignment.start,
        children: [
          if (!core && !isUser) avatarSlot,
          Flexible(
            child: Column(
              crossAxisAlignment:
                  isUser ? CrossAxisAlignment.end : CrossAxisAlignment.start,
              children: [
                _MessageActionMenu(
                  text: message.body,
                  onReply: onReply,
                  onDelete: onDelete,
                  child: ConstrainedBox(
                    constraints: BoxConstraints(
                      maxWidth: min(
                        isUser ? 420.0 : 620.0,
                        MediaQuery.sizeOf(context).width * (isUser ? 0.84 : 0.92),
                      ),
                    ),
                    child: Material(
                      key: ValueKey('chat_bubble_${message.id}'),
                      color: bubbleColor,
                      elevation: 0,
                      borderRadius: BorderRadius.only(
                        topLeft: Radius.circular(isUser ? XcagiShapeTokens.large : XcagiShapeTokens.small),
                        topRight: Radius.circular(isUser ? XcagiShapeTokens.small : XcagiShapeTokens.large),
                        bottomLeft: const Radius.circular(XcagiShapeTokens.large),
                        bottomRight: const Radius.circular(XcagiShapeTokens.large),
                      ),
                      child: Padding(
                        padding: EdgeInsets.symmetric(
                          horizontal: openReply ? 0 : XcagiSpacing.md,
                          vertical: openReply ? XcagiSpacing.sm : XcagiSpacing.md,
                        ),
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          mainAxisSize: MainAxisSize.min,
                          children: [
                            if (quote.isNotEmpty) ...[
                              Container(
                                constraints: const BoxConstraints(
                                  maxWidth: 236,
                                ),
                                padding: const EdgeInsets.symmetric(
                                  horizontal: 8,
                                  vertical: 6,
                                ),
                                decoration: BoxDecoration(
                                  color: textColor.withValues(alpha: 0.06),
                                  borderRadius: BorderRadius.circular(6),
                                ),
                                child: Text(
                                  quote,
                                  maxLines: 2,
                                  overflow: TextOverflow.ellipsis,
                                  style: TextStyle(
                                    color: textColor.withValues(alpha: 0.8),
                                    fontSize: 12,
                                    height: 1.33,
                                    letterSpacing: 0,
                                  ),
                                ),
                              ),
                              const SizedBox(height: 6),
                            ],
                            if (relayProgress != null) ...[
                              _RelayProgressCard(
                                progress: relayProgress!,
                                cancelling: cancellingRelay,
                                onCancel: onCancelRelay,
                              ),
                              const SizedBox(height: 8),
                            ],
                            if (message.status == ChatDeliveryStatus.sending && message.body.length > 16384)
                              Text(visibleBody, style: bodyStyle)
                            else
                              _ChatRichBody(
                                text: visibleBody,
                                formatProse: openReply && message.status != ChatDeliveryStatus.sending && message.body.length <= 32768,
                                codeBackground: colors.surfaceHigh,
                                style: bodyStyle,
                              ),
                            if (toolCalls.isNotEmpty &&
                                onShowTimeline != null) ...[
                              const SizedBox(height: 10),
                              if (openReply)
                                TextButton.icon(
                                  onPressed: onShowTimeline,
                                  icon: const Icon(Icons.timeline, size: 18),
                                  label: const Text('查看执行记录'),
                                )
                              else
                                _MiniTimeline(
                                  calls: toolCalls,
                                  onTap: onShowTimeline!,
                                ),
                            ],
                          ],
                        ),
                      ),
                    ),
                  ),
                ),
                if (completed || onOpenOriginalTask != null)
                  Wrap(crossAxisAlignment: WrapCrossAlignment.center, children: [
                    if (completed) ...[
                      IconButton(
                        tooltip: '复制回复',
                        onPressed: () => _copyChatText(context, message.body),
                        icon: Icon(AppIcons.copy, size: 18, color: colors.textSecondary),
                      ),
                      IconButton(
                        tooltip: '引用回复', onPressed: onReply,
                        icon: Icon(Icons.reply_rounded, size: 21, color: colors.textSecondary),
                      ),
                    ],
                    if (onOpenOriginalTask != null)
                      TextButton.icon(onPressed: onOpenOriginalTask,
                          icon: const Icon(Icons.assignment_outlined, size: 18),
                          label: const Text('核对关联任务')),
                  ]),
                if (feedback != null) feedback!,
                if (needsReceipt)
                  Wrap(spacing: 8, crossAxisAlignment: WrapCrossAlignment.center, children: [
                    Semantics(
                      liveRegion: true,
                      excludeSemantics: true,
                      label: '原任务回执未核实，请先核对真实状态，不要重复提交',
                      child: Text(
                        message.status == ChatDeliveryStatus.pending ? '结果待核对' : '结果未确认',
                        style: TextStyle(color: colors.danger, fontSize: 12, fontWeight: FontWeight.w500),
                      ),
                    ),
                    if (onResend != null)
                      TextButton(
                        onPressed: onResend,
                        style: TextButton.styleFrom(minimumSize: const Size(48, 44)),
                        child: const Text('核对结果'),
                      ),
                  ])
                else if (!core && message.status != ChatDeliveryStatus.sending && timeText.isNotEmpty)
                  Padding(
                    padding: const EdgeInsets.only(top: 3, left: 4, right: 4),
                    child: Text(timeText, style: TextStyle(color: colors.textSecondary,
                        fontSize: 11, height: 1.27, fontWeight: FontWeight.w500)),
                  ),
              ],
            ),
          ),
          if (!core && isUser) avatarSlot,
        ],
      ),
    );
  }
}

/// Assistant 气泡底部嵌入的 dev-loop mini timeline：4 图标水平排列 + 连接线，
/// 点击跳转 TimelineScreen 查看完整调用详情。
class _MiniTimeline extends StatelessWidget {
  const _MiniTimeline({required this.calls, required this.onTap});

  final List<Map<String, Object?>> calls;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    final colors = AppTheme.colors(context);
    return GestureDetector(
      behavior: HitTestBehavior.opaque,
      onTap: onTap,
      child: Container(
        padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 8),
        decoration: BoxDecoration(
          color: colors.surfaceHigh.withValues(alpha: 0.5),
          borderRadius: BorderRadius.circular(8),
          border: Border.all(
            color: colors.divider.withValues(alpha: 0.6),
            width: 0.5,
          ),
        ),
        child: Row(
          crossAxisAlignment: CrossAxisAlignment.center,
          children: [
            Text(
              '闭环',
              style: TextStyle(
                color: colors.textSecondary,
                fontSize: 10,
                fontWeight: FontWeight.w600,
                letterSpacing: 0.5,
              ),
            ),
            const SizedBox(width: 8),
            Expanded(child: _buildNodes(colors)),
            const SizedBox(width: 6),
            Icon(Icons.chevron_right, size: 14, color: colors.textTertiary),
          ],
        ),
      ),
    );
  }

  Widget _buildNodes(XcagiThemeColors colors) {
    final children = <Widget>[];
    for (var i = 0; i < calls.length; i++) {
      final call = calls[i];
      children.add(_MiniTimelineNode(call: call, colors: colors));
      if (i < calls.length - 1) {
        children.add(
          Expanded(
            child: Padding(
              padding: const EdgeInsets.only(top: 10.5, left: 2, right: 2),
              child: _MiniTimelineConnector(
                colors: colors,
                success: _callSuccess(call),
              ),
            ),
          ),
        );
      }
    }
    return Row(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: children,
    );
  }

  /// 已完成的步骤（success 为 null）按成功处理；只有显式 success=false 才视为失败。
  bool _callSuccess(Map<String, Object?> call) {
    final v = call['success'];
    if (v is bool) return v;
    return true;
  }
}

class _MiniTimelineNode extends StatelessWidget {
  const _MiniTimelineNode({required this.call, required this.colors});

  final Map<String, Object?> call;
  final XcagiThemeColors colors;

  @override
  Widget build(BuildContext context) {
    final icon = _iconFor(call['icon'] ?? '');
    final success = call['success'] != false;
    final color = success ? colors.success : colors.danger;
    final label = _shortLabel(call['label'] as String? ?? '');
    return Column(
      mainAxisSize: MainAxisSize.min,
      children: [
        Container(
          width: 22,
          height: 22,
          decoration: BoxDecoration(
            color: color.withValues(alpha: 0.12),
            shape: BoxShape.circle,
          ),
          child: Icon(icon, size: 13, color: color),
        ),
        const SizedBox(height: 3),
        SizedBox(
          width: 22,
          child: Text(
            label,
            maxLines: 1,
            overflow: TextOverflow.ellipsis,
            textAlign: TextAlign.center,
            style: TextStyle(
              color: colors.textSecondary,
              fontSize: 9,
              height: 1.0,
              fontWeight: FontWeight.w500,
              letterSpacing: 0,
            ),
          ),
        ),
      ],
    );
  }

  String _shortLabel(String raw) {
    if (raw.isEmpty) return raw;
    if (raw.startsWith('创建分支')) return '分支';
    if (raw.startsWith('验证')) return '验证';
    if (raw.startsWith('推送')) return '推送';
    if (raw.contains('CLI')) return 'CLI';
    if (raw.contains('执行')) return '执行';
    if (raw.length <= 2) return raw;
    return raw.substring(0, 2);
  }

  IconData _iconFor(Object? icon) {
    switch (icon) {
      case 'branch':
        return Icons.call_split;
      case 'check':
        return Icons.check_circle_outline;
      case 'upload':
        return Icons.cloud_upload_outlined;
      case 'terminal':
      default:
        return Icons.terminal;
    }
  }
}

class _MiniTimelineConnector extends StatelessWidget {
  const _MiniTimelineConnector({required this.colors, required this.success});

  final XcagiThemeColors colors;
  final bool success;

  @override
  Widget build(BuildContext context) {
    return Container(
      height: 1,
      color: success
          ? colors.success.withValues(alpha: 0.5)
          : colors.divider.withValues(alpha: 0.7),
    );
  }
}
