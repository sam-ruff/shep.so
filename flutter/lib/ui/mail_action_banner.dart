import 'package:flutter/material.dart';
import '../model/workspace.dart';
import 'controls.dart';
import 'icons.dart';
import 'theme.dart';

/// Text of the single review notice for [count] changes, naming the first.
String reviewSummary(int count, String? first) {
  final detail = first ?? 'A mail change needs review.';
  return count == 1 ? detail : '$count mail changes need review. $detail';
}

/// Shared by the inbox and pushed reader; errors remain separate from expiry.
class MailActionBanner extends StatelessWidget {
  const MailActionBanner({super.key, required this.workspace});
  final Workspace workspace;
  @override
  Widget build(BuildContext context) {
    final c = ShepColors.of(context);
    final label = workspace.actionNotice;
    return Column(
      mainAxisSize: MainAxisSize.min,
      children: [
        if (workspace.notice != null && workspace.notice != 'Message updated')
          Semantics(
            liveRegion: true,
            child: NoticeBar(child: Text(workspace.notice!)),
          ),
        if (label != null)
          Semantics(
            liveRegion: true,
            child: ToastCard(
              trailing: [
                if (workspace.undo != null)
                  TextButton(
                    onPressed: workspace.undo,
                    child: const Text('Undo'),
                  ),
                if (workspace.moves.visible)
                  IconButton(
                    tooltip: 'Dismiss move notification',
                    onPressed: workspace.moves.dismiss,
                    icon: const ShepIcon('close', size: 18),
                  ),
              ],
              child: Text(label),
            ),
          ),
        for (final action in workspace.mailActivityPending.take(1))
          Semantics(
            liveRegion: true,
            child: ToastCard(
              trailing: [
                if (action.canResume)
                  TextButton(
                    onPressed: () => workspace.cancelMailActivity(action),
                    child: const Text('Cancel'),
                  ),
              ],
              child: Text(
                action.status == 'waiting'
                    ? 'Mail change waiting for connection'
                    : 'Mail change waiting to sync',
              ),
            ),
          ),
        if (workspace.undoFailures.isNotEmpty)
          Semantics(
            liveRegion: true,
            child: Material(
              color: c.errorSurface,
              child: Padding(
                padding: const EdgeInsets.only(left: 16, right: 4),
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    Row(
                      children: [
                        Expanded(
                          child: Text(
                            '${workspace.undoFailures.length} ${workspace.undoFailures.length == 1 ? 'move needs' : 'moves need'} review.',
                            style: TextStyle(color: c.text),
                          ),
                        ),
                        IconButton(
                          tooltip: 'Dismiss Undo errors',
                          onPressed: workspace.dismissUndoFailures,
                          icon: const ShepIcon('close', size: 18),
                        ),
                      ],
                    ),
                    Wrap(
                      alignment: WrapAlignment.end,
                      children: [
                        if (workspace.undoFailures.any(
                          (r) => !r.restoreCommitted,
                        ))
                          TextButton(
                            onPressed: workspace.retryUndos,
                            child: const Text('Retry Undo'),
                          ),
                        if (workspace.undoFailures.any(
                          (r) => r.restoreCommitted,
                        ))
                          TextButton(
                            onPressed: workspace.refreshRestored,
                            child: const Text('Refresh restored mail'),
                          ),
                      ],
                    ),
                  ],
                ),
              ),
            ),
          ),
        // One notice for every change needing review; each decision reveals
        // the next.
        for (final action in workspace.mailActivityReview.take(1))
          Semantics(
            liveRegion: true,
            child: Material(
              color: c.errorSurface,
              child: Padding(
                padding: const EdgeInsets.only(left: 16, right: 4),
                child: Row(
                  children: [
                    Expanded(
                      child: Text(
                        reviewSummary(
                          workspace.mailActivityReview.length,
                          action.error,
                        ),
                        style: TextStyle(color: c.text),
                      ),
                    ),
                    TextButton(
                      onPressed: () => workspace.retryMailActivity(action),
                      child: Text(
                        action.status == 'rejected' ? 'Retry' : 'Review',
                      ),
                    ),
                  ],
                ),
              ),
            ),
          ),
      ],
    );
  }
}
