import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';

/// Registers process-wide Flutter and platform error handlers for release builds.
///
/// In debug mode, framework errors keep their default console presentation and
/// red error widget so developers still see full diagnostics immediately.
void installMobileErrorHandlers({
  bool releaseMode = kReleaseMode,
  void Function(FlutterErrorDetails details)? onFlutterError,
  bool Function(Object error, StackTrace stack)? onPlatformError,
}) {
  final previousFlutterError = FlutterError.onError;
  FlutterError.onError = (FlutterErrorDetails details) {
    if (onFlutterError != null) {
      onFlutterError(details);
    } else if (releaseMode) {
      debugPrint('XCAGI FlutterError: ${details.exceptionAsString()}');
    } else if (previousFlutterError != null) {
      previousFlutterError(details);
    } else {
      FlutterError.presentError(details);
    }
  };

  PlatformDispatcher.instance.onError = (Object error, StackTrace stack) {
    if (onPlatformError != null) {
      return onPlatformError(error, stack);
    }
    if (releaseMode) {
      debugPrint('XCAGI UncaughtError: $error');
      return true;
    }
    debugPrint('XCAGI UncaughtError: $error\n$stack');
    return false;
  };

  if (releaseMode) {
    ErrorWidget.builder = (FlutterErrorDetails details) {
      return const MobileErrorFallback();
    };
  }
}

/// Branded, zero-dependency fallback rendered when a widget subtree fails to build.
///
/// Intentionally avoids `Theme.of(context)` and `Scaffold` so it remains safe
/// even if the failure occurs above `MaterialApp`.
class MobileErrorFallback extends StatelessWidget {
  const MobileErrorFallback({
    super.key,
    this.title = '页面暂时遇到异常',
    this.message = '已安全保护当前数据，请返回上一页或重新打开应用。',
    this.onRetry,
  });

  final String title;
  final String message;
  final VoidCallback? onRetry;

  @override
  Widget build(BuildContext context) {
    return Directionality(
      textDirection: TextDirection.ltr,
      child: ColoredBox(
        color: const Color(0xFF111214),
        child: Center(
          child: Padding(
            padding: const EdgeInsets.symmetric(horizontal: 24, vertical: 32),
            child: ConstrainedBox(
              constraints: const BoxConstraints(maxWidth: 320),
              child: DecoratedBox(
                decoration: BoxDecoration(
                  color: const Color(0xFF1B1D21),
                  borderRadius: BorderRadius.circular(16),
                  border: Border.all(color: const Color(0xFF2D3138)),
                ),
                child: Padding(
                  padding: const EdgeInsets.all(20),
                  child: Column(
                    mainAxisSize: MainAxisSize.min,
                    children: [
                      const Icon(
                        Icons.error_outline_rounded,
                        color: Color(0xFFF59E0B),
                        size: 32,
                      ),
                      const SizedBox(height: 12),
                      Text(
                        title,
                        textAlign: TextAlign.center,
                        style: const TextStyle(
                          color: Color(0xFFF3F4F6),
                          fontSize: 16,
                          fontWeight: FontWeight.w600,
                          decoration: TextDecoration.none,
                        ),
                      ),
                      const SizedBox(height: 8),
                      Text(
                        message,
                        textAlign: TextAlign.center,
                        style: const TextStyle(
                          color: Color(0xFF9CA3AF),
                          fontSize: 13,
                          height: 1.45,
                          decoration: TextDecoration.none,
                        ),
                      ),
                      if (onRetry != null) ...[
                        const SizedBox(height: 16),
                        GestureDetector(
                          onTap: onRetry,
                          child: DecoratedBox(
                            decoration: BoxDecoration(
                              color: const Color(0xFF2563EB),
                              borderRadius: BorderRadius.circular(10),
                            ),
                            child: const Padding(
                              padding: EdgeInsets.symmetric(
                                horizontal: 18,
                                vertical: 10,
                              ),
                              child: Text(
                                '重试',
                                style: TextStyle(
                                  color: Colors.white,
                                  fontSize: 14,
                                  fontWeight: FontWeight.w600,
                                  decoration: TextDecoration.none,
                                ),
                              ),
                            ),
                          ),
                        ),
                      ],
                    ],
                  ),
                ),
              ),
            ),
          ),
        ),
      ),
    );
  }
}
