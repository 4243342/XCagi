import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:xcagi_flutter_poc/src/app/mobile_error_boundary.dart';

void main() {
  tearDown(() {
    ErrorWidget.builder = ErrorWidget.new;
    FlutterError.onError = FlutterError.presentError;
    PlatformDispatcher.instance.onError = null;
  });

  testWidgets('MobileErrorFallback renders safely without MaterialApp', (
    WidgetTester tester,
  ) async {
    var retried = false;
    await tester.pumpWidget(
      MobileErrorFallback(onRetry: () => retried = true),
    );

    expect(find.text('页面暂时遇到异常'), findsOneWidget);
    expect(find.text('已安全保护当前数据，请返回上一页或重新打开应用。'), findsOneWidget);
    expect(find.text('重试'), findsOneWidget);

    await tester.tap(find.text('重试'));
    expect(retried, isTrue);
  });

  testWidgets('release error handler replaces ErrorWidget with safe fallback', (
    WidgetTester tester,
  ) async {
    FlutterErrorDetails? captured;
    installMobileErrorHandlers(
      releaseMode: true,
      onFlutterError: (details) => captured = details,
    );

    final details = FlutterErrorDetails(
      exception: StateError('secret-internal-token-123'),
    );
    FlutterError.onError?.call(details);
    expect(captured, same(details));

    final fallback = ErrorWidget.builder(details);
    expect(fallback, isA<MobileErrorFallback>());

    await tester.pumpWidget(fallback);
    expect(find.text('页面暂时遇到异常'), findsOneWidget);
    expect(find.textContaining('secret-internal-token-123'), findsNothing);
  });

  test('platform error handler delegates uncaught errors', () {
    Object? caughtError;
    installMobileErrorHandlers(
      releaseMode: true,
      onPlatformError: (error, _) {
        caughtError = error;
        return true;
      },
    );

    final handled = PlatformDispatcher.instance.onError?.call(
      ArgumentError('boom'),
      StackTrace.empty,
    );
    expect(handled, isTrue);
    expect(caughtError, isA<ArgumentError>());
  });
}
