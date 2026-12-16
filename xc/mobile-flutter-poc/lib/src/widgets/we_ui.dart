import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import '../theme/app_theme.dart';
import '../theme/app_icons.dart';
part 'we_ui_cells.part.dart';
part 'we_ui_dialog.part.dart';

class WeTopBar extends StatelessWidget {
  const WeTopBar({
    super.key, required this.title, this.titleWidget, this.onBack,
    this.showBack = false, this.actions = const [], this.height = 64,
    this.floating = false, this.background,
  });

  final String title;
  final Widget? titleWidget;
  final VoidCallback? onBack;
  final bool showBack, floating;
  final Color? background;
  final List<Widget> actions;
  final double height;

  @override
  Widget build(BuildContext context) {
    final colors = AppTheme.colors(context);
    final text = Theme.of(context).textTheme;
    Widget group(Widget child) => floating
        ? Material(
            shape: StadiumBorder(side: BorderSide(color: colors.divider.withValues(alpha: .7), width: .6)),
            color: colors.surface, shadowColor: Colors.black26, elevation: 2,
            clipBehavior: Clip.antiAlias, child: child)
        : child;
    return Column(children: [
      Container(
        key: ValueKey('we_top_bar_surface_$title'),
        height: height, color: background ?? colors.surface,
        padding: EdgeInsets.symmetric(horizontal: floating ? 16 : 0),
        child: Row(children: [
          if (showBack || onBack != null) ...[
            group(IconButton(
              onPressed: onBack ?? () => Navigator.of(context).maybePop(),
              icon: floating ? const Icon(Icons.arrow_back_ios_new_rounded, size: 19)
                  : const Icon(AppIcons.back, size: 24),
              color: colors.textPrimary, tooltip: '返回',
            )),
            if (floating) const SizedBox(width: 12),
          ] else if (!floating) const SizedBox(width: 16),
          Expanded(child: titleWidget ?? Text(title, maxLines: 1, overflow: TextOverflow.ellipsis,
              style: text.titleMedium?.copyWith(color: colors.textPrimary,
                  fontWeight: floating ? FontWeight.w600 : null))),
          if (actions.isNotEmpty)
            group(Row(mainAxisSize: MainAxisSize.min, children: actions)),
          if (!floating) SizedBox(width: actions.isEmpty ? 16 : 12),
        ]),
      ),
      if (!floating)
        Divider(key: ValueKey('we_top_bar_divider_$title'), height: .5,
            thickness: .5, color: colors.divider.withValues(alpha: .4)),
    ]);
  }
}

class WeSectionCaption extends StatelessWidget {
  const WeSectionCaption(this.text, {super.key});

  final String text;

  @override
  Widget build(BuildContext context) {
    final colors = AppTheme.colors(context);
    final textTheme = Theme.of(context).textTheme;
    return ColoredBox(
      color: colors.page,
      child: SizedBox(
        width: double.infinity,
        child: Padding(
          padding: const EdgeInsets.fromLTRB(20, 16, 20, 8),
          child: Text(
            text,
            maxLines: 1,
            overflow: TextOverflow.ellipsis,
            style: textTheme.labelSmall?.copyWith(color: colors.textSecondary),
          ),
        ),
      ),
    );
  }
}

class WeCellGroup extends StatelessWidget {
  const WeCellGroup({super.key, required this.children});

  final List<Widget> children;

  @override
  Widget build(BuildContext context) {
    final colors = AppTheme.colors(context);
    return Container(
      margin: const EdgeInsets.symmetric(horizontal: 16),
      clipBehavior: Clip.antiAlias,
      decoration: BoxDecoration(
        color: colors.surface,
        borderRadius: BorderRadius.circular(XcagiShapeTokens.large),
        border: Border.all(color: colors.divider.withValues(alpha: 0.45)),
      ),
      child: Column(children: children),
    );
  }
}

class WeCell extends StatelessWidget {
  const WeCell({
    super.key,
    required this.title,
    this.subtitle = '',
    this.subtitleMaxLines = 2,
    this.value = '',
    this.icon,
    this.iconColor = AppTheme.brand,
    this.iconBg = AppTheme.brandContainer,
    this.trailing,
    this.onTap,
    this.titleColor = AppTheme.textPrimary,
    this.showArrow = true,
    this.showDivider = true,
  });

  final String title;
  final String subtitle;
  final int? subtitleMaxLines;
  final String value;
  final IconData? icon;
  final Color iconColor;
  final Color iconBg;
  final Widget? trailing;
  final VoidCallback? onTap;
  final Color titleColor;
  final bool showArrow;
  final bool showDivider;

  @override
  Widget build(BuildContext context) {
    final colors = AppTheme.colors(context);
    final textTheme = Theme.of(context).textTheme;
    final effectiveIconColor = switch (iconColor) {
      AppTheme.brand => colors.brand,
      AppTheme.success => colors.success,
      AppTheme.warning => colors.warning,
      AppTheme.danger => colors.danger,
      AppTheme.textPrimary => colors.textPrimary,
      AppTheme.textSecondary => colors.textSecondary,
      AppTheme.textTertiary => colors.textTertiary,
      _ => iconColor,
    };
    final effectiveIconBg = switch (iconBg) {
      AppTheme.brandContainer => colors.brandContainer,
      AppTheme.surfaceHigh => colors.surfaceHigh,
      AppTheme.page => colors.page,
      AppTheme.surface => colors.surface,
      _ => iconBg,
    };
    final effectiveTitleColor = switch (titleColor) {
      AppTheme.textPrimary => colors.textPrimary,
      AppTheme.textSecondary => colors.textSecondary,
      AppTheme.textTertiary => colors.textTertiary,
      AppTheme.danger => colors.danger,
      _ => titleColor,
    };
    return WeCellSurface(
      onTap: onTap,
      child: Column(
        children: [
          Padding(
            padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 12),
            child: ConstrainedBox(
              constraints: const BoxConstraints(minHeight: 36),
              child: Row(
                children: [
                  if (icon != null) ...[
                    Container(
                      key: ValueKey('we_cell_icon_box_$title'),
                      width: 36,
                      height: 36,
                      decoration: BoxDecoration(
                        color: effectiveIconBg,
                        borderRadius:
                            BorderRadius.circular(XcagiShapeTokens.medium),
                      ),
                      alignment: Alignment.center,
                      child: Icon(
                        icon,
                        key: ValueKey('we_cell_icon_$title'),
                        size: 20,
                        color: effectiveIconColor,
                      ),
                    ),
                    const SizedBox(width: 14),
                  ],
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          title,
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                          style: textTheme.bodyLarge?.copyWith(
                            color: effectiveTitleColor,
                            fontWeight: FontWeight.w500,
                          ),
                        ),
                        if (subtitle.trim().isNotEmpty)
                          Text(
                            subtitle,
                            maxLines: subtitleMaxLines,
                            overflow: subtitleMaxLines == null ? null : TextOverflow.ellipsis,
                            style: textTheme.bodySmall?.copyWith(
                              color: colors.textSecondary,
                            ),
                          ),
                      ],
                    ),
                  ),
                  if (value.trim().isNotEmpty) ...[
                    ConstrainedBox(
                      constraints: BoxConstraints(
                        maxWidth: MediaQuery.sizeOf(context).width * 0.32,
                      ),
                      child: Text(
                        value,
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: textTheme.bodyMedium?.copyWith(
                          color: colors.textSecondary,
                        ),
                      ),
                    ),
                    if (showArrow) const SizedBox(width: 4),
                  ],
                  if (trailing != null)
                    trailing!
                  else if (showArrow)
                    Icon(
                      key: ValueKey('we_cell_arrow_$title'),
                      Icons.chevron_right,
                      size: 16,
                      color: Theme.of(
                        context,
                      ).colorScheme.onSurfaceVariant.withValues(alpha: 0.62),
                    ),
                ],
              ),
            ),
          ),
          if (showDivider)
            Divider(
              height: 0.5,
              indent: icon == null ? 16 : 66,
              thickness: 0.5,
            ),
        ],
      ),
    );
  }
}

class WeActionIcon extends StatelessWidget {
  const WeActionIcon({super.key, required this.icon, required this.title, this.tool = false});
  final IconData icon;
  final String title;
  final bool tool;

  @override
  Widget build(BuildContext context) {
    final colors = AppTheme.colors(context);
    final (top, base) = switch (icon) {
      AppIcons.approval || AppIcons.plan || AppIcons.camera => (const Color(0xFF1FB79A), const Color(0xFF007F79)),
      AppIcons.talk || AppIcons.write || AppIcons.attach => (const Color(0xFFAD7BFF), const Color(0xFF7341DC)),
      AppIcons.photo || AppIcons.notes => (const Color(0xFFFFA149), const Color(0xFFE45923)),
      _ => (const Color(0xFF629DFF), const Color(0xFF345DE9)),
    };
    final size = tool ? 62.0 : 52.0;
    return Container(
      key: ValueKey(tool ? 'chat_tool_icon_box_$title' : 'we_cell_icon_box_$title'),
      width: size, height: size,
      decoration: ShapeDecoration(
        color: tool ? Color.alphaBlend(top.withValues(alpha: .10), colors.surface) : null,
        shape: RoundedSuperellipseBorder(borderRadius: BorderRadius.circular(size * .38)),
        gradient: tool ? null : LinearGradient(
          begin: Alignment.topLeft, end: Alignment.bottomRight, colors: [top, base]),
        shadows: tool ? null : [BoxShadow(color: base.withValues(alpha: .23),
          offset: const Offset(0, 5), blurRadius: 10, spreadRadius: -3)],
      ),
      child: Icon(icon, key: ValueKey('we_cell_icon_$title'), size: 27,
          color: tool ? (Theme.of(context).brightness == Brightness.dark ? top : base) : Colors.white,
          fill: tool ? 0 : 1, weight: tool ? 380 : 440),
    );
  }
}

class WeCellSurface extends StatefulWidget {
  const WeCellSurface({super.key, required this.child, this.onTap, this.radius = 0, this.color});
  final double radius;
  final Color? color;
  final Widget child;
  final VoidCallback? onTap;

  @override
  State<WeCellSurface> createState() => _WeCellSurfaceState();
}

class _WeCellSurfaceState extends State<WeCellSurface> {
  bool _pressed = false;

  @override
  Widget build(BuildContext context) {
    final reduced = AppTheme.motionDuration(context) == Duration.zero;
    return AnimatedScale(
      scale: _pressed && widget.onTap != null && !reduced ? (widget.radius > 0 ? 0.955 : 0.99) : 1,
      duration:
          AppTheme.motionDuration(context, milliseconds: _pressed ? 100 : 180),
      curve: Curves.easeOutCubic,
      child: Material(
        color: widget.color ?? AppTheme.colors(context).surface,
        borderRadius: BorderRadius.circular(widget.radius),
        clipBehavior: Clip.antiAlias,
        child: InkWell(
          onTap: widget.onTap,
          splashFactory:
              reduced ? NoSplash.splashFactory : InkSparkle.splashFactory,
          onHighlightChanged: (value) {
            if (_pressed != value) setState(() => _pressed = value);
          },
          child: widget.child,
        ),
      ),
    );
  }
}
