import 'dart:io';
import 'dart:ui' as ui;

import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import '../policy/avatar_policy.dart';
import '../policy/pinned_ids.dart';
import '../theme/app_theme.dart';

class AssistantPortrait extends StatelessWidget {
  const AssistantPortrait(this.name, {super.key, required this.size});
  final String name;
  final double size;

  @override
  Widget build(BuildContext context) {
    final colors = AppTheme.colors(context);
    return Container(
      padding: const EdgeInsets.all(2),
      decoration: BoxDecoration(shape: BoxShape.circle, color: colors.surface, boxShadow: [
        BoxShadow(color: colors.brand.withValues(alpha: .24), blurRadius: 26, offset: const Offset(-5, 5)),
        BoxShadow(color: colors.brandGradientEnd.withValues(alpha: .16), blurRadius: 24, offset: const Offset(8, -3)),
      ]),
      child: AppAvatar(
        fallback: chatAvatarFallback(conversationId: PinnedIds.assistant, hasEmployeeProfile: false),
        size: size, borderRadius: BorderRadius.circular(size), contentDescription: name,
      ),
    );
  }
}

class AppAvatar extends StatelessWidget {
  const AppAvatar({
    super.key,
    this.imageSource,
    required this.fallback,
    required this.size,
    required this.borderRadius,
    this.contentDescription,
  });

  final String? imageSource;
  final AppAvatarFallback fallback;
  final double size;
  final BorderRadius borderRadius;
  final String? contentDescription;

  @override
  Widget build(BuildContext context) {
    final source = imageSource?.trim();
    final effectiveSource = source == null || source.isEmpty ? null : source;
    final decodeSize = avatarDecodeSize(
      size, MediaQuery.maybeDevicePixelRatioOf(context) ?? 1.0,
    );

    return Semantics(
      label: contentDescription,
      image: true,
      child: ClipOval(
        child: SizedBox.square(
          dimension: size,
          child: effectiveSource == null
              ? _fallbackImage(decodeSize)
              : _sourceImage(effectiveSource, decodeSize),
        ),
      ),
    );
  }

  Widget _sourceImage(String source, int decodeSize) {
    // 员工头像池以资源路径下发，直接按内置资源加载。
    if (source.startsWith('assets/')) {
      return Image(
        image: _boundedAvatar(AssetImage(source), decodeSize),
        fit: BoxFit.cover,
        width: size,
        height: size,
        errorBuilder: (_, __, ___) => _fallbackImage(decodeSize),
      );
    }
    final provider = appAvatarImageProviderForSource(source);
    if (provider == null) return _fallbackImage(decodeSize);
    return Image(
      image: _boundedAvatar(provider, decodeSize),
      fit: BoxFit.cover,
      width: size,
      height: size,
      errorBuilder: (_, __, ___) => _fallbackImage(decodeSize),
      loadingBuilder: (context, child, loadingProgress) {
        if (loadingProgress == null) return child;
        return _fallbackImage(decodeSize);
      },
    );
  }

  Widget _fallbackImage(int decodeSize) {
    return Image(
      image: _boundedAvatar(AssetImage(fallback.assetPath), decodeSize),
      fit: BoxFit.cover,
      width: size,
      height: size,
    );
  }
}

/// Quantized physical pixel targets keep decoded variants bounded.
int avatarDecodeSize(double logicalSize, double devicePixelRatio) {
  final physical = logicalSize * devicePixelRatio;
  if (!physical.isFinite || physical <= 0) return 64;
  for (final bucket in const [64, 128, 256, 512]) {
    if (physical <= bucket) return bucket;
  }
  return 512;
}

ImageProvider<Object> _boundedAvatar(ImageProvider<Object> provider, int size) =>
    ResizeImage(provider, width: size, height: size, policy: ResizeImagePolicy.fit);

ImageProvider<Object>? appAvatarImageProviderForSource(String source) {
  final text = source.trim();
  if (text.isEmpty) return null;
  final uri = Uri.tryParse(text);
  final scheme = uri?.scheme.toLowerCase() ?? '';
  if (scheme == 'http' || scheme == 'https') return NetworkImage(text);
  if (scheme == 'content') return AndroidContentUriImageProvider(text);
  if (scheme == 'file' && uri != null) return FileImage(File.fromUri(uri));
  return FileImage(File(text));
}

class AndroidContentUriImageProvider
    extends ImageProvider<AndroidContentUriImageProvider> {
  const AndroidContentUriImageProvider(
    this.uri, {
    this.channel = const MethodChannel('xcagi/content_uri'),
  });

  final String uri;
  final MethodChannel channel;

  @override
  Future<AndroidContentUriImageProvider> obtainKey(
    ImageConfiguration configuration,
  ) {
    return SynchronousFuture<AndroidContentUriImageProvider>(this);
  }

  @override
  ImageStreamCompleter loadImage(
    AndroidContentUriImageProvider key,
    ImageDecoderCallback decode,
  ) {
    return MultiFrameImageStreamCompleter(
      codec: _loadAsync(key, decode),
      scale: 1,
      debugLabel: key.uri,
      informationCollector: () => [
        DiagnosticsProperty<String>('Content URI', key.uri),
      ],
    );
  }

  Future<ui.Codec> _loadAsync(
    AndroidContentUriImageProvider key,
    ImageDecoderCallback decode,
  ) async {
    final bytes = await key.channel.invokeMethod<Uint8List>('readBytes', {
      'uri': key.uri,
    });
    if (bytes == null || bytes.isEmpty) {
      throw StateError('Empty content uri image: ${key.uri}');
    }
    final buffer = await ui.ImmutableBuffer.fromUint8List(bytes);
    return decode(buffer);
  }

  @override
  bool operator ==(Object other) {
    return other is AndroidContentUriImageProvider && other.uri == uri;
  }

  @override
  int get hashCode => uri.hashCode;
}

class UnreadBadge extends StatelessWidget {
  const UnreadBadge({super.key, required this.count, this.compact = false});

  final int count;
  final bool compact;

  @override
  Widget build(BuildContext context) {
    if (count <= 0) return const SizedBox.shrink();

    final colors = AppTheme.colors(context);
    final label = count > 99 ? '99+' : '$count';
    final minSize = compact ? 16.0 : (count > 99 ? 25.0 : 21.0);
    final horizontalPadding = label.length > 1 ? (compact ? 4.5 : 6.0) : 0.0;

    return Semantics(
      label: '$count 条未读消息',
      child: Container(
        constraints: BoxConstraints(minWidth: minSize, minHeight: minSize),
        height: minSize,
        padding: EdgeInsets.symmetric(horizontal: horizontalPadding),
        decoration: BoxDecoration(
          color: colors.danger,
          borderRadius: BorderRadius.circular(minSize / 2),
          border: Border.all(
            color: colors.surface,
            width: compact ? 1.25 : 1.5,
          ),
        ),
        alignment: Alignment.center,
        child: Text(
          label,
          textAlign: TextAlign.center,
          style: TextStyle(
            color: Colors.white,
            fontSize: compact ? 9.0 : 10.0,
            height: 1.0,
            fontWeight: FontWeight.w700,
            letterSpacing: 0,
            fontFeatures: const [FontFeature.tabularFigures()],
          ),
        ),
      ),
    );
  }
}
