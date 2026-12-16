part of 'chat_screen.dart';

// 超级员工会话解析与工具卡片组件。
class _EmployeeConversationRef {
  const _EmployeeConversationRef({
    required this.modId,
    required this.employeeId,
  });

  final String modId;
  final String employeeId;
}

_EmployeeConversationRef? _parseEmployeeConversationRef(
  String? conversationId,
) {
  final raw = conversationId?.trim() ?? '';
  if (!raw.startsWith('employee:')) return null;
  final parts = raw.split(':');
  if (parts.length != 3) return null;
  final modId = parts[1].trim();
  final employeeId = parts[2].trim();
  if (modId.isEmpty || employeeId.isEmpty) return null;
  return _EmployeeConversationRef(modId: modId, employeeId: employeeId);
}

AiEmployeeProfile? _findEmployeeProfile(
  List<AiEmployeeProfile> employees,
  _EmployeeConversationRef ref,
) {
  for (final employee in employees) {
    if (employee.modId == ref.modId && employee.employeeId == ref.employeeId) {
      return employee;
    }
  }
  return null;
}

AiEmployeeProfile? _employeePlaceholderFromRef(_EmployeeConversationRef? ref) {
  if (ref == null) return null;
  return AiEmployeeProfile(
    modId: ref.modId,
    modName: ref.modId,
    modDescription: '',
    modVersion: '',
    modAuthor: '',
    industryName: '',
    employeeId: ref.employeeId,
    name: ref.employeeId,
    title: ref.employeeId,
    summary: '',
    apiBasePath: '',
    phoneChannel: '',
    workflowPlaceholder: false,
    profileSource: 'conversation-ref',
    marketConnected: false,
    marketPkgId: '',
    marketVersion: '',
    marketAuthor: '',
    marketMaterialCategory: '',
    marketLicenseScope: '',
    marketSecurityLevel: '',
  );
}

String _shortGitBranchLabel(String branch) {
  final clean = branch.trim();
  final index = clean.lastIndexOf('/');
  if (index < 0 || index == clean.length - 1) return clean;
  return clean.substring(index + 1);
}

String _take(String value, int maxLength) {
  final text = value.trim();
  if (text.length <= maxLength) return text;
  return text.substring(0, maxLength);
}

class _ChatToolAction {
  const _ChatToolAction({
    required this.icon,
    required this.title,
    required this.onTap,
  });

  final IconData icon;
  final String title;
  final VoidCallback onTap;
}

class _ChatToolCardPanel extends StatelessWidget {
  const _ChatToolCardPanel({required this.actions});

  final List<_ChatToolAction> actions;

  @override
  Widget build(BuildContext context) {
    final fontSize = MediaQuery.textScalerOf(context).scale(13);
    final lineHeight =
        fontSize * (Theme.of(context).textTheme.labelMedium?.height ?? 1.3);
    return Padding(
      key: const ValueKey('chat_tool_card_panel'),
      padding: const EdgeInsets.fromLTRB(12, 8, 12, 20),
      child: LayoutBuilder(builder: (context, constraints) {
        final columns =
            ((constraints.maxWidth + 12) / (max(82.0, fontSize * 5) + 12))
                .floor()
                .clamp(1, 4);
        final compact = columns == 4 && fontSize <= 13;
        final height = compact ? 92.0 : max(92.0, 75 + lineHeight * 2);
        return GridView(
          gridDelegate: SliverGridDelegateWithFixedCrossAxisCount(
            crossAxisCount: columns, mainAxisSpacing: 18, crossAxisSpacing: 12, mainAxisExtent: height),
          padding: EdgeInsets.zero, physics: const NeverScrollableScrollPhysics(), shrinkWrap: true,
          children: [for (final action in actions)
            _ChatToolCard(action: action, height: height, maxLines: compact ? 1 : 2)],
        );
      }),
    );
  }
}

class _ChatToolCard extends StatelessWidget {
  const _ChatToolCard(
      {required this.action, required this.height, required this.maxLines});

  final _ChatToolAction action;
  final double height;
  final int maxLines;

  @override
  Widget build(BuildContext context) {
    final colors = AppTheme.colors(context);
    return SizedBox(
      key: ValueKey('chat_tool_card_${action.title}'),
      height: height,
      child: WeCellSurface(
        onTap: action.onTap, color: Colors.transparent, radius: 16,
        child: Column(children: [
          WeActionIcon(icon: action.icon, title: action.title, tool: true),
          const SizedBox(height: 8),
          Text(action.title, maxLines: maxLines, overflow: TextOverflow.ellipsis,
              textAlign: TextAlign.center, style: Theme.of(context).textTheme.labelMedium?.copyWith(
                  color: colors.textPrimary, fontWeight: FontWeight.w500)),
        ]),
      ),
    );
  }
}
