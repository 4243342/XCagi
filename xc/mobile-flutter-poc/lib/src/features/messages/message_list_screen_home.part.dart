part of 'message_list_screen.dart';

// 会话动作面板、首页头部与空状态组件。
class _ConversationSheetAction {
  const _ConversationSheetAction({
    required this.label,
    required this.onTap,
    this.danger = false,
  });

  final String label;
  final VoidCallback onTap;
  final bool danger;
}

class _ConversationActionSheet extends StatelessWidget {
  const _ConversationActionSheet({required this.title, required this.actions});

  final String title;
  final List<_ConversationSheetAction> actions;

  @override
  Widget build(BuildContext context) {
    final colors = AppTheme.colors(context);
    final theme = Theme.of(context);
    final colorScheme = theme.colorScheme;
    final textTheme = theme.textTheme;
    return SafeArea(
      top: false,
      child: SingleChildScrollView(
        padding: const EdgeInsets.only(bottom: XcagiSpacing.lg),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            if (title.isNotEmpty) ...[
              Padding(
                padding: const EdgeInsets.symmetric(
                  horizontal: XcagiSpacing.lg,
                  vertical: XcagiSpacing.sm,
                ),
                child: Text(
                  title,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  textAlign: TextAlign.center,
                  style: textTheme.labelMedium?.copyWith(
                    color: colorScheme.onSurfaceVariant,
                  ),
                ),
              ),
              Divider(
                height: 0.5,
                thickness: 0.5,
                color: colorScheme.outlineVariant,
              ),
            ],
            for (var index = 0; index < actions.length; index++) ...[
              SizedBox(
                height: 52,
                width: double.infinity,
                child: TextButton(
                  onPressed: actions[index].onTap,
                  style: TextButton.styleFrom(
                    foregroundColor: actions[index].danger
                        ? colors.danger
                        : colors.textPrimary,
                    shape: const RoundedRectangleBorder(),
                  ),
                  child: Text(
                    actions[index].label,
                    style: textTheme.bodyLarge?.copyWith(
                      color: actions[index].danger
                          ? colors.danger
                          : colorScheme.onSurface,
                    ),
                  ),
                ),
              ),
              if (index < actions.length - 1)
                Divider(
                  height: 0.5,
                  thickness: 0.5,
                  color: colorScheme.outlineVariant,
                ),
            ],
          ],
        ),
      ),
    );
  }
}

class _MessageHomeHeader extends StatelessWidget {
  const _MessageHomeHeader({
    required this.query,
    required this.onQueryChanged,
    required this.onClearQuery,
    required this.onMenuSelected,
  });

  final String query;
  final ValueChanged<String> onQueryChanged;
  final VoidCallback onClearQuery;
  final ValueChanged<String> onMenuSelected;

  @override
  Widget build(BuildContext context) {
    return Padding(
      key: const ValueKey('message_home_header_padding'),
      padding: const EdgeInsets.fromLTRB(16, 0, 16, 6),
      child: Column(
        children: [
          Row(
            children: [
              const Spacer(),
              IconButton(
                tooltip: '通知与公告',
                onPressed: () => onMenuSelected('notifications'),
                icon: const Icon(Icons.notifications_outlined),
              ),
              _HeaderPlusMenu(onSelected: onMenuSelected),
            ],
          ),
          const SizedBox(
            key: ValueKey('message_home_header_search_gap'),
            height: 8,
          ),
          _SearchBarField(
            value: query,
            onValueChanged: onQueryChanged,
            onClear: onClearQuery,
          ),
        ],
      ),
    );
  }
}

class _ConversationEmptyEntry {
  const _ConversationEmptyEntry({
    required this.loading,
    this.query = '',
    this.onClearQuery,
  });

  final bool loading;
  final String query;
  final VoidCallback? onClearQuery;
}

class _ConversationEmptyState extends StatelessWidget {
  const _ConversationEmptyState({
    required this.loading,
    this.query = '',
    this.onClearQuery,
  });

  final bool loading;
  final String query;
  final VoidCallback? onClearQuery;

  @override
  Widget build(BuildContext context) {
    final colors = AppTheme.colors(context);
    final textTheme = Theme.of(context).textTheme;
    final trimmedQuery = query.trim();
    final isSearching = trimmedQuery.isNotEmpty;
    return SizedBox(
      height: 420,
      child: Center(
        child: Padding(
          padding: const EdgeInsets.symmetric(horizontal: 32),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              if (loading) ...[
                SizedBox(
                  width: 28,
                  height: 28,
                  child: CircularProgressIndicator(
                    strokeWidth: 2,
                    color: colors.brand,
                  ),
                ),
                const SizedBox(height: 10),
              ] else ...[
                Icon(
                  isSearching
                      ? Icons.search_off_rounded
                      : Icons.chat_bubble_outline_rounded,
                  size: 40,
                  color: colors.textTertiary.withValues(alpha: 0.65),
                ),
                const SizedBox(height: 12),
              ],
              Text(
                loading
                    ? '正在同步…'
                    : isSearching
                        ? '未找到「$trimmedQuery」相关会话'
                        : '暂无会话',
                textAlign: TextAlign.center,
                style: textTheme.bodyLarge?.copyWith(color: colors.textSecondary),
              ),
              if (!loading && isSearching && onClearQuery != null) ...[
                const SizedBox(height: 12),
                TextButton(
                  key: const ValueKey('message_empty_clear_search_button'),
                  onPressed: () {
                    HapticFeedback.selectionClick();
                    onClearQuery!();
                  },
                  style: TextButton.styleFrom(
                    foregroundColor: colors.brand,
                    backgroundColor: colors.brand.withValues(alpha: 0.08),
                    padding: const EdgeInsets.symmetric(
                      horizontal: 18,
                      vertical: 8,
                    ),
                    shape: RoundedRectangleBorder(
                      borderRadius: BorderRadius.circular(18),
                    ),
                  ),
                  child: const Text('清空搜索'),
                ),
              ],
            ],
          ),
        ),
      ),
    );
  }
}
