import 'dart:async';

import 'package:flutter/material.dart';

import 'src/app/mobile_error_boundary.dart';
import 'src/app/mobile_startup_shell.dart';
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

  @override
  void dispose() {
    unawaited(_repository.dispose());
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return MobileStartupApp(repository: _repository);
  }
}
