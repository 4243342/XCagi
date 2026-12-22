import 'package:flutter/cupertino.dart' show CupertinoPageTransitionsBuilder;
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:xcagi_flutter_poc/src/features/messages/message_list_screen.dart';
import 'package:xcagi_flutter_poc/src/features/shell/home_shell.dart';
import 'package:xcagi_flutter_poc/src/models/conversation.dart';
import 'package:xcagi_flutter_poc/src/theme/app_theme.dart';
import 'package:xcagi_flutter_poc/src/widgets/app_avatar.dart';
import 'package:xcagi_flutter_poc/src/widgets/we_ui.dart';

void main() {
  test('light and dark themes define polished snackbar, selection, tooltip, and transition defaults', () {
    for (final theme in [AppTheme.light(), AppTheme.dark()]) {
      final isLight = theme.brightness == Brightness.light;
      final expectedPrimary = isLight
          ? AppTheme.brand
          : XcagiThemeColors.dark.brand;

      expect(theme.snackBarTheme.behavior, SnackBarBehavior.floating);
      expect(theme.snackBarTheme.shape, isA<RoundedRectangleBorder>());
      expect(theme.textSelectionTheme.cursorColor, expectedPrimary);
      expect(theme.textSelectionTheme.selectionHandleColor, expectedPrimary);
      expect(theme.tooltipTheme.waitDuration, const Duration(milliseconds: 500));
      expect(
        theme.pageTransitionsTheme.builders[TargetPlatform.iOS],
        isA<CupertinoPageTransitionsBuilder>(),
      );
      expect(
        theme.pageTransitionsTheme.builders[TargetPlatform.android],
        isA<FadeForwardsPageTransitionsBuilder>(),
      );
    }
  });

  testWidgets('bottom nav shows compact unread badge on 消息 tab with 99+ cap', (
    tester,
  ) async {
    await tester.pumpWidget(
      MaterialApp(
        theme: AppTheme.light(),
        home: Scaffold(
          bottomNavigationBar: WeBottomNavBar(
            currentIndex: 0,
            messageUnreadCount: 0,
            onSelect: (_) {},
          ),
        ),
      ),
    );
    expect(find.byKey(const ValueKey('bottom_nav_badge_chat')), findsNothing);

    await tester.pumpWidget(
      MaterialApp(
        theme: AppTheme.light(),
        home: Scaffold(
          bottomNavigationBar: WeBottomNavBar(
            currentIndex: 0,
            messageUnreadCount: 7,
            onSelect: (_) {},
          ),
        ),
      ),
    );
    expect(find.byKey(const ValueKey('bottom_nav_badge_chat')), findsOneWidget);
    expect(find.text('7'), findsOneWidget);

    await tester.pumpWidget(
      MaterialApp(
        theme: AppTheme.light(),
        home: Scaffold(
          bottomNavigationBar: WeBottomNavBar(
            currentIndex: 0,
            messageUnreadCount: 128,
            onSelect: (_) {},
          ),
        ),
      ),
    );
    expect(find.text('99+'), findsOneWidget);
  });

  testWidgets('message list search shows hint, search empty state, and clear action', (
    tester,
  ) async {
    final items = [
      const ConversationItem(
        id: 'assistant-1',
        type: ConversationType.pinnedAssistant,
        title: '小C助理',
        subtitle: '随时为你服务',
        timestampText: '09:30',
        unreadCount: 3,
      ),
      const ConversationItem(
        id: 'employee-1',
        type: ConversationType.aiTask,
        title: '市场分析员',
        subtitle: '周报已生成',
        timestampText: '08:15',
      ),
    ];

    await tester.pumpWidget(
      MaterialApp(
        theme: AppTheme.light(),
        home: Scaffold(body: MessageListScreen(items: items)),
      ),
    );

    final field = tester.widget<TextField>(find.byType(TextField));
    expect(field.textInputAction, TextInputAction.search);
    expect(field.decoration?.hintText, isNull);
    expect(find.byType(Divider), findsNothing);
    expect(find.byType(UnreadBadge), findsOneWidget);

    await tester.enterText(find.byType(TextField), '不存在的会话');
    await tester.pump();

    expect(find.text('未找到「不存在的会话」相关会话'), findsOneWidget);
    expect(
      find.byKey(const ValueKey('message_empty_clear_search_button')),
      findsOneWidget,
    );
    expect(
      find.byKey(const ValueKey('message_search_clear_button')),
      findsOneWidget,
    );

    await tester.tap(
      find.byKey(const ValueKey('message_empty_clear_search_button')),
    );
    await tester.pump();

    expect(find.text('小C助理'), findsOneWidget);
    expect(find.text('市场分析员'), findsOneWidget);
    expect(find.text('未找到「不存在的会话」相关会话'), findsNothing);
  });

  testWidgets('WeDialog fits safely inside a narrow 320px viewport', (
    tester,
  ) async {
    tester.view.devicePixelRatio = 1;
    tester.view.physicalSize = const Size(320, 640);
    addTearDown(tester.view.resetDevicePixelRatio);
    addTearDown(tester.view.resetPhysicalSize);

    var confirmed = false;
    await tester.pumpWidget(
      MaterialApp(
        theme: AppTheme.light(),
        home: Scaffold(
          body: WeDialog(
            title: '确认删除会话',
            message: '删除后仅隐藏本地会话列表入口，不影响历史任务数据。',
            confirmText: '确认删除',
            confirmDanger: true,
            onDismiss: () {},
            onConfirm: () => confirmed = true,
          ),
        ),
      ),
    );

    expect(tester.takeException(), isNull);
    final dialogSize = tester.getSize(find.byKey(const ValueKey('we_dialog_confirm')));
    expect(dialogSize.width, lessThanOrEqualTo(136));
    await tester.tap(find.byKey(const ValueKey('we_dialog_confirm')));
    expect(confirmed, isTrue);
  });
}
