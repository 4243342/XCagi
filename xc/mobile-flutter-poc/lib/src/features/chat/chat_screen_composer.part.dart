part of 'chat_screen.dart';

// 输入区与 git 操作条组件。
class _Composer extends StatelessWidget {
  const _Composer({
    required this.controller,
    required this.focusNode,
    this.coreAssistant = false,
    this.onIntelligence,
    this.onApproval,
    this.approvalLabel = '审批',
    required this.onSend,
    required this.onStop,
    required this.busy,
    this.topContent,
    required this.showTools,
    required this.onToggleTools,
    required this.onVoice,
  });

  final TextEditingController controller;
  final FocusNode focusNode;
  final bool coreAssistant;
  final VoidCallback? onIntelligence;
  final VoidCallback? onApproval;
  final String approvalLabel;
  final VoidCallback? onSend;
  final VoidCallback onStop;
  final bool busy;
  final Widget? topContent;
  final bool showTools;
  final VoidCallback onToggleTools;
  final VoidCallback onVoice;

  @override
  Widget build(BuildContext context) {
    final colors = AppTheme.colors(context);
    final theme = Theme.of(context);
    final colorScheme = theme.colorScheme;
    final textTheme = theme.textTheme;
    final inputStyle = textTheme.bodyMedium?.copyWith(fontSize: coreAssistant ? 16 : null);
    final input = TextField(
      controller: controller,
      focusNode: focusNode,
      minLines: 1,
      maxLines: MediaQuery.sizeOf(context).height - MediaQuery.viewInsetsOf(context).bottom < 360 ? 2 : 5,
      keyboardType: TextInputType.multiline,
      textInputAction: TextInputAction.newline,
      style: inputStyle?.copyWith(color: colors.textPrimary),
      decoration: InputDecoration(
        isDense: true,
        hintText: coreAssistant ? '发消息或安排工作' : '发消息',
        hintStyle: inputStyle?.copyWith(color: colors.textSecondary),
        border: InputBorder.none,
        contentPadding: const EdgeInsets.symmetric(
          horizontal: XcagiSpacing.md,
          vertical: XcagiSpacing.sm,
        ),
      ),
    );
    final motion = AppTheme.motionDuration(context);
    final ink = colors.textPrimary;
    final tint = Color.alphaBlend(ink.withValues(alpha: .055), colors.surface);
    final tools = IconButton(
      tooltip: '更多工具',
      onPressed: () {
        HapticFeedback.selectionClick();
        onToggleTools();
      },
      style: IconButton.styleFrom(backgroundColor: coreAssistant ? tint : null, foregroundColor: ink),
      icon: AnimatedRotation(turns: showTools ? .125 : 0, duration: motion,
          child: const Icon(AppIcons.add, size: 24, weight: 380)),
    );
    final send = ValueListenableBuilder<TextEditingValue>(
      valueListenable: controller,
      builder: (context, value, _) {
        final empty = !busy && value.text.trim().isEmpty;
        final VoidCallback? activeSend = onSend == null
            ? null
            : () {
                HapticFeedback.lightImpact();
                onSend!();
              };
        void activeStop() {
          HapticFeedback.mediumImpact();
          onStop();
        }
        void activeVoice() {
          HapticFeedback.selectionClick();
          onVoice();
        }
        return AnimatedSwitcher(
          duration: motion, switchInCurve: Curves.easeOutCubic,
          // 状态切换后立即移除旧操作，避免退出动画期间仍能点击发送或停止。
          layoutBuilder: (current, _) => current ?? const SizedBox.shrink(),
          transitionBuilder: (child, animation) => FadeScaleTransition(animation: animation, child: child),
          child: coreAssistant
              ? IconButton.filled(
                  key: ValueKey((empty, busy)),
                  tooltip: empty ? '语音' : busy ? '停止' : '发送',
                  onPressed: empty ? activeVoice : busy ? activeStop : activeSend,
                  style: IconButton.styleFrom(backgroundColor: ink, foregroundColor: colors.surface),
                  icon: Icon(empty ? AppIcons.activity : busy ? Icons.stop_rounded : Icons.arrow_upward_rounded,
                      size: 24, weight: 500))
              : empty ? const SizedBox.shrink() : FilledButton(
                  key: ValueKey(busy),
                  style: FilledButton.styleFrom(
                    minimumSize: const Size(64, 44), padding: const EdgeInsets.symmetric(horizontal: 14),
                    textStyle: textTheme.labelLarge,
                    backgroundColor: busy ? colorScheme.errorContainer : colors.brand,
                    foregroundColor: busy ? colorScheme.onErrorContainer : colorScheme.onPrimary,
                  ),
                  onPressed: busy ? activeStop : activeSend,
                  child: Text(busy ? '停止' : '发送', maxLines: 1,
                      style: TextStyle(fontSize: inputStyle?.fontSize,
                          height: textTheme.labelLarge?.height, fontWeight: textTheme.labelLarge?.fontWeight)),
                ),
        );
      },
    );
    return SafeArea(
      top: false,
      child: Container(
        key: const ValueKey('chat_composer_surface'),
        decoration: BoxDecoration(
          color: colors.surface,
          border: coreAssistant
              ? null
              : Border(
                  top: BorderSide(
                    color: colorScheme.outlineVariant,
                    width: 0.5,
                  ),
                ),
        ),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            if (topContent != null) topContent!,
            if (coreAssistant)
              Padding(
                padding: const EdgeInsets.fromLTRB(12, 8, 12, 8),
                child: ListenableBuilder(
                  listenable: focusNode,
                  builder: (context, child) => AnimatedContainer(
                    key: const ValueKey('core_assistant_composer'),
                    duration: motion, curve: Curves.easeOutCubic,
                    padding: const EdgeInsets.fromLTRB(7, 7, 7, 6),
                    decoration: BoxDecoration(
                      color: colors.surface, borderRadius: BorderRadius.circular(28),
                      border: Border.all(color: focusNode.hasFocus ? colors.brand.withValues(alpha: .48) : colors.divider, width: .7),
                      boxShadow: [
                        BoxShadow(color: colorScheme.shadow.withValues(alpha: .07), blurRadius: 22, offset: const Offset(0, 4)),
                        if (focusNode.hasFocus) BoxShadow(color: colors.brand.withValues(alpha: .09), blurRadius: 24),
                      ],
                    ),
                    child: child,
                  ),
                  child: Column(mainAxisSize: MainAxisSize.min, children: [
                    input,
                    const SizedBox(height: 4),
                    Row(children: [
                      tools,
                      if (onIntelligence != null)
                        IconButton(
                          tooltip: '智能等级',
                          onPressed: () {
                            HapticFeedback.selectionClick();
                            onIntelligence!();
                          },
                          icon: Icon(Icons.tune_rounded, color: ink, size: 21),
                        ),
                      Expanded(child: Align(alignment: Alignment.centerLeft,
                        child: onApproval == null ? null : Tooltip(message: '下一轮：$approvalLabel',
                          child: TextButton.icon(
                            style: TextButton.styleFrom(
                              backgroundColor: approvalLabel == '审批' ? tint : colors.brandContainer,
                              foregroundColor: approvalLabel == '审批' ? ink : colors.momentAccent,
                              padding: const EdgeInsets.symmetric(horizontal: 12)),
                            onPressed: () {
                              HapticFeedback.selectionClick();
                              onApproval!();
                            },
                            icon: const Icon(Icons.verified_user_outlined, size: 17),
                            label: Text(approvalLabel, maxLines: 1),
                          )))),
                      send,
                    ]),
                  ]),
                ),
              )
            else
              Padding(
                padding: const EdgeInsets.symmetric(horizontal: XcagiSpacing.sm, vertical: XcagiSpacing.sm),
                child: Row(
                  crossAxisAlignment: CrossAxisAlignment.end,
                  children: [
                    IconButton(
                      tooltip: '语音',
                      onPressed: () {
                        HapticFeedback.selectionClick();
                        onVoice();
                      },
                      icon: Icon(AppIcons.mic, size: 22, color: colors.textStrongSecondary),
                    ),
                    const SizedBox(width: 6),
                    Expanded(
                      child: Container(
                        key: const ValueKey('chat_composer_input_surface'),
                        constraints: const BoxConstraints(minHeight: 44),
                        decoration: BoxDecoration(
                          color: colors.surfaceHigh,
                          borderRadius: BorderRadius.circular(XcagiShapeTokens.extraLarge),
                          border: Border.all(color: colors.divider, width: 0.5),
                        ),
                        alignment: Alignment.center,
                        child: input,
                      ),
                    ),
                    const SizedBox(width: 6),
                    tools,
                    send,
                  ],
                ),
              ),
          ],
        ),
      ),
    );
  }
}

class _ChatGitActionBar extends StatelessWidget {
  const _ChatGitActionBar({
    required this.branch,
    required this.branches,
    required this.running,
    required this.onSelectBranch,
    required this.onDiff,
    required this.onMerge,
    required this.onDiscard,
  });

  final String branch;
  final List<String> branches;
  final bool running;
  final VoidCallback? onSelectBranch;
  final VoidCallback onDiff;
  final VoidCallback onMerge;
  final VoidCallback onDiscard;

  @override
  Widget build(BuildContext context) {
    final colors = AppTheme.colors(context);
    final selectable = onSelectBranch != null && branches.length > 1;
    final suffix = _shortGitBranchLabel(branch);
    return Padding(
      padding: const EdgeInsets.fromLTRB(10, 4, 10, 0),
      child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
        TextButton.icon(
          onPressed: selectable ? onSelectBranch : null,
          icon: const Icon(Icons.call_merge, size: 16),
          label: Text(selectable ? '开发任务分支 · $suffix（点此切换）' : '开发任务分支 · $suffix',
              maxLines: 1, overflow: TextOverflow.ellipsis),
          style: TextButton.styleFrom(disabledForegroundColor: colors.textSecondary),
        ),
        Wrap(spacing: 4, children: [
          for (final (label, icon, color, handler) in [
            ('查看 diff', Icons.difference, colors.textPrimary, onDiff),
            ('合并到主干', Icons.call_merge, colors.brand, onMerge),
            ('丢弃', Icons.delete_outline, colors.danger, onDiscard),
          ])
            TextButton.icon(
              onPressed: running ? null : handler,
              icon: Icon(icon, size: 16), label: Text(label),
              style: TextButton.styleFrom(
                foregroundColor: color, backgroundColor: color.withValues(alpha: .08),
                padding: const EdgeInsets.symmetric(horizontal: 10),
              ),
            ),
        ]),
      ]),
    );
  }
}
