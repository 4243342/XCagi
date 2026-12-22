import 'dart:async';

import 'package:flutter/material.dart';

import 'src/app/mobile_error_boundary.dart';
import 'src/app/mobile_startup_shell.dart';
import 'src/autonomy/mobile_autonomy_bootstrap.dart';
import 'src/data/mobile_repository.dart';

void main() {
  WidgetsFlutterBinding.ensureInitialized();
  installMobileErrorHandlers();
  // Bound decoded images retained by the framework's existing LRU.
  PaintingBinding.instance.imageCache
    ..maximumSize = 256
    ..maximumSizeBytes = 48 * 1024 * 1024;
  runApp(const XcagiMobileApp());
}

typedef XcagiFlutterPocApp = XcagiMobileApp;

class XcagiMobileApp extends StatefulWidget {
  const XcagiMobileApp({super.key});

  @override
  State<XcagiMobileApp> createState() => _XcagiMobileAppState();
}

class _XcagiMobileAppState extends State<XcagiMobileApp> {
  late final MobileRepository _repository = MobileRepository();
  MobileAutonomyBootstrap? _autonomy;

  @override
  void initState() {
    super.initState();
    unawaited(_initAutonomy());
  }

  Future<void> _initAutonomy() async {
    try {
      final autonomy = await bootstrapMobileAutonomy();
      if (!mounted) {
        await autonomy.dispose();
        return;
      }
      _autonomy = autonomy;
      WidgetsBinding.instance.addPostFrameCallback((_) {
        unawaited(autonomy.notifyStartupComplete());
      });
    } catch (error) {
      debugPrint('XCAGI autonomy bootstrap skipped: $error');
    }
  }

  @override
  void dispose() {
    final autonomy = _autonomy;
    _autonomy = null;
    if (autonomy != null) {
      unawaited(autonomy.dispose());
    }
    unawaited(_repository.dispose());
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return MobileStartupApp(repository: _repository);
  }
}
