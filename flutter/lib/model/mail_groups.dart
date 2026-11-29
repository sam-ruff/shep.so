import 'dart:async';
import '../data/groups.dart';
import 'mail.dart' show newDraftIdentity;
import 'mail_selection.dart';

class _Review {
  _Review(this.job, this.selection, this.capture);
  final GroupJob job;
  final MailSelection selection;
  final SelectionCapture capture;
}

class _Undo {
  _Undo(this.job);
  final GroupJob job;
  bool unknown = false, busy = false;
  String? error;
}

/// Drives the durable group journal: one frozen review at a time, one owned
/// step at a time, bounded History pages and explicit failure decisions.
/// Membership stays in the repository; this controller holds counts only.
class MailGroups {
  MailGroups({
    required this.repository,
    required this.changed,
    required this.refreshMail,
    this.retryDelays = const [
      Duration(seconds: 15),
      Duration(seconds: 30),
      Duration(minutes: 1),
      Duration(minutes: 2),
    ],
  });
  final GroupRepository repository;
  final void Function() changed;
  final Future<void> Function() refreshMail;

  /// Backoff between attempts while the server cannot be reached; the last
  /// delay repeats.
  final List<Duration> retryDelays;

  /// Why steps are waiting, while the server cannot be reached.
  String? waiting;
  bool _foreground = true;
  int _waitingAttempts = 0, _lifecycle = 0;
  Timer? _waitingRetry;
  List<GroupJob> jobs = [];
  List<GroupJob> activeJobs = [];
  List<GroupJob> observedJobs = [];
  int attentionCount = 0;
  GroupJob? attentionTarget, updatedJob;
  String? removedJob;
  int updateRevision = 0;
  final _undos = <String, _Undo>{};
  GroupJob? _blockedUndo;
  bool undoPending(GroupJob job) =>
      _undos.containsKey(job.id) || _blockedUndo?.id == job.id;
  bool undoDeciding(GroupJob job) => _undos[job.id]?.busy == true;
  GroupJob? get failedUndo =>
      _blockedUndo ??
      _undos.values.where((request) => request.error != null).firstOrNull?.job;
  String? get undoError => _blockedUndo != null
      ? 'Undo is catching up. Retry Undo for ${_blockedUndo!.title} after a saved decision finishes.'
      : _undos.values
            .where((request) => request.error != null)
            .firstOrNull
            ?.error;
  _Review? _review;
  GroupJob? get review => _review?.job;
  bool deciding = false;
  bool _approvalUnknown = false;
  String? _cleanup;
  GroupJob? completed;
  bool preparing = false, running = false, historyLoading = false;
  bool _disposed = false, _pumpAgain = false, _historyAgain = false;
  Completer<void> _historyIdle = Completer<void>()..complete();
  String? error, historyError;
  Timer? _toast, _repaint;

  GroupJob? get active => activeJobs
      .where((j) => j.state == 'running' || j.state == 'undoing')
      .firstOrNull;
  Iterable<GroupJob> get needingReview => jobs.where((j) => j.attention > 0);
  bool get idle => !running && !preparing && review == null;

  Future<GroupJob?> prepare(
    MailSelection selection,
    GroupAction action, {
    String? folder,
  }) async {
    final capture = selection.capture;
    if (_disposed ||
        preparing ||
        deciding ||
        review != null ||
        capture == null) {
      return null;
    }
    final snapshot = capture.snapshot;
    final id = newDraftIdentity();
    preparing = true;
    error = null;
    changed();
    try {
      if (_cleanup case final old?) {
        if (!await _retire(old)) return null;
      }
      if (!selection.owns(capture) || _disposed) return null;
      GroupJob job;
      try {
        job = GroupJob(
          await repository.groups({
                'kind': 'prepare',
                'id': id,
                'selection': snapshot.id,
                'expected': snapshot.revision,
                'action': action.toJson(folder: folder),
                'scope': capture.scope,
              })
              as Map<String, dynamic>,
        );
      } catch (_) {
        // Recover the reserved identity rather than creating another review.
        job = await _inspect(id);
        if (job.state != 'review') rethrow;
      }
      if (_disposed || !selection.owns(capture)) {
        await _retire(id);
        return null;
      }
      _review = _Review(job, selection, capture);
      _approvalUnknown = false;
      return review;
    } catch (e) {
      await _retire(id);
      if (!_disposed && selection.owns(capture)) {
        error = 'Could not prepare this action. $e';
      }
      return null;
    } finally {
      preparing = false;
      if (!_disposed) changed();
    }
  }

  Future<GroupJob> _inspect(String id) async => GroupJob(
    await repository.groups({'kind': 'inspect', 'id': id})
        as Map<String, dynamic>,
  );

  Future<bool> _retire(String id) async {
    try {
      await repository.groups({'kind': 'decline', 'id': id});
      if (_cleanup == id) _cleanup = null;
      return true;
    } catch (e) {
      _cleanup = id;
      if (!_disposed) {
        error = 'Could not close the saved review. Retry this action. $e';
      }
      return false;
    }
  }

  Future<bool> approve({String? expected}) async {
    final current = _review;
    if (_disposed ||
        deciding ||
        current == null ||
        (expected != null && expected != current.job.id)) {
      return false;
    }
    if (!current.selection.owns(current.capture)) {
      await decline(expected: current.job.id);
      if (_disposed || (_review != null && _review != current)) return false;
      error = 'The selection changed. Review the selected messages again.';
      changed();
      return false;
    }
    deciding = true;
    error = null;
    changed();
    try {
      GroupJob job;
      final saved = _approvalUnknown ? await _inspect(current.job.id) : null;
      if (saved != null && !saved.inReview) {
        job = saved;
      } else {
        _approvalUnknown = true;
        try {
          job = GroupJob(
            await repository.groups({'kind': 'approve', 'id': current.job.id})
                as Map<String, dynamic>,
          );
        } catch (_) {
          job = await _inspect(current.job.id);
          _approvalUnknown = false;
          if (job.inReview) rethrow;
        }
      }
      if (!job.active && !job.finished) {
        throw StateError(
          'This saved review is no longer open. Cancel and review again.',
        );
      }
      _approved(current, job);
      return true;
    } catch (e) {
      if (!_disposed && _review == current) {
        error =
            'Could not confirm this action. Retry checks its saved status. $e';
      }
      return false;
    } finally {
      deciding = false;
      if (!_disposed) changed();
    }
  }

  void _approved(_Review current, GroupJob job) {
    _approvalUnknown = false;
    if (_cleanup == current.job.id) _cleanup = null;
    current.selection.complete(current.capture);
    if (_disposed || _review != current) return;
    _review = null;
    _replace(job);
    unawaited(refreshMail());
    unawaited(pump());
  }

  Future<bool> decline({String? expected}) async {
    final current = _review;
    if (deciding ||
        current == null ||
        (expected != null && expected != current.job.id)) {
      return false;
    }
    deciding = true;
    changed();
    try {
      if (_approvalUnknown) {
        final job = await _inspect(current.job.id);
        if (job.active || job.finished) {
          _approved(current, job);
          return true;
        }
        _approvalUnknown = false;
      }
      if (!await _retire(current.job.id)) return false;
      if (_review == current) _review = null;
      error = null;
      return true;
    } catch (e) {
      if (!_disposed) error = 'Could not check the saved action. Retry. $e';
      return false;
    } finally {
      deciding = false;
      if (!_disposed) changed();
    }
  }

  Future<void> retryPending() async {
    if (_disposed || deciding) return;
    final cleanup = _cleanup;
    if (cleanup == null) {
      if (review == null) await pump();
      return;
    }
    deciding = true;
    changed();
    try {
      if (await _retire(cleanup)) error = null;
    } finally {
      deciding = false;
      if (!_disposed) changed();
    }
  }

  /// Leaving the foreground stops the step loop and its retries, because a
  /// mobile system may cut a background app's network. Returning resumes
  /// any waiting work at once.
  void foreground(bool active) {
    if (_foreground && !active) _lifecycle++;
    _foreground = active;
    _waitingRetry?.cancel();
    _waitingRetry = null;
    if (active && !_disposed) unawaited(pump());
  }

  void _waitForConnection(String reason) {
    waiting = reason;
    final delay =
        retryDelays[_waitingAttempts.clamp(0, retryDelays.length - 1)];
    _waitingAttempts++;
    _waitingRetry?.cancel();
    _waitingRetry = Timer(delay, () {
      _waitingRetry = null;
      if (_foreground && !_disposed) unawaited(pump());
    });
  }

  /// Executes owned steps until the journal is idle or paused. A second call
  /// while running only asks the loop to continue. A step whose server could
  /// not be reached stays queued and the loop retries after a backoff.
  Future<void> pump() async {
    if (_disposed) return;
    if (running) {
      _pumpAgain = true;
      return;
    }
    running = true;
    error = null;
    _waitingRetry?.cancel();
    _waitingRetry = null;
    final lifecycle = _lifecycle;
    changed();
    try {
      var steps = 0;
      do {
        _pumpAgain = false;
        while (!_disposed && lifecycle == _lifecycle) {
          final reply = await repository.groupStep();
          if (_disposed) return;
          if (reply['idle'] == true) {
            waiting = null;
            _waitingAttempts = 0;
            break;
          }
          if (reply['requires_credentials'] != null) {
            throw StateError(
              'The account credential is unavailable. Reconnect it in Preferences and retry.',
            );
          }
          if (reply['outcome'] == 'waiting') {
            _waitForConnection(
              reply['reason'] as String? ?? 'Could not reach the mail server',
            );
            _pumpAgain = false;
            break;
          }
          waiting = null;
          _waitingAttempts = 0;
          steps++;
          _requestRepaint();
          if (steps % 10 == 0) await refreshHistory();
        }
      } while (_pumpAgain && !_disposed);
    } catch (e) {
      error = 'Group action stopped. Retry to continue. $e';
    } finally {
      _repaint?.cancel();
      _repaint = null;
      if (!_disposed) await refreshHistory();
      // The loop is only idle once History reflects its last receipt.
      running = false;
      if (!_disposed) {
        unawaited(refreshMail());
        changed();
        if (_pumpAgain) unawaited(pump());
      }
    }
  }

  void _requestRepaint() {
    if (_repaint != null) return;
    // Repaint at most every 250 ms while steps land; the final refresh
    // happens when the loop stops.
    _repaint = Timer(const Duration(milliseconds: 250), () {
      _repaint = null;
      if (_disposed) return;
      unawaited(refreshMail());
      unawaited(refreshHistory());
    });
  }

  Future<void> refreshHistory() {
    if (_disposed) return Future.value();
    _historyAgain = true;
    if (historyLoading) return _historyIdle.future;
    _historyIdle = Completer<void>();
    historyLoading = true;
    unawaited(_observeHistory());
    return _historyIdle.future;
  }

  Future<void> _observeHistory() async {
    final idle = _historyIdle;
    try {
      while (_historyAgain && !_disposed) {
        _historyAgain = false;
        final revision = updateRevision;
        try {
          final data = await repository.groups({
            'kind': 'history',
            'tracked': activeJobs.map((j) => j.id).toList(),
          });
          if (_disposed) return;
          if (revision != updateRevision) {
            _historyAgain = true;
            continue;
          }
          final previous = {
            for (final j in [...jobs, ...activeJobs]) j.id: j,
          };
          jobs = (data['jobs'] as List)
              .map((j) => GroupJob(j as Map<String, dynamic>))
              .toList();
          activeJobs =
              (data['active'] as List? ?? jobs.where((j) => j.active).toList())
                  .map(
                    (j) =>
                        j is GroupJob ? j : GroupJob(j as Map<String, dynamic>),
                  )
                  .toList();
          attentionCount =
              data['attention'] as int? ??
              needingReview.fold(0, (n, j) => n + j.attention);
          attentionTarget = data['attention_job'] is Map<String, dynamic>
              ? GroupJob(data['attention_job'] as Map<String, dynamic>)
              : null;
          final tracked = (data['tracked'] as List? ?? [])
              .map((j) => GroupJob(j as Map<String, dynamic>))
              .toList();
          observedJobs = [
            ...tracked,
            ...observedJobs.where((j) => !tracked.any((t) => t.id == j.id)),
          ].take(20).toList();
          for (final job in [
            ...jobs,
            ...(data['tracked'] as List? ?? []).map(
              (j) => GroupJob(j as Map<String, dynamic>),
            ),
          ]) {
            final before = previous[job.id];
            if (before != null && before.active && job.finished) {
              _announce(job);
            }
          }
          historyError = null;
          if (data['runnable'] == true && !running) unawaited(pump());
        } catch (e) {
          if (_disposed) return;
          if (revision != updateRevision) {
            _historyAgain = true;
            continue;
          }
          historyError = 'Could not read group History. $e';
        }
        if (!_disposed) changed();
      }
    } finally {
      historyLoading = false;
      if (!_disposed) changed();
      idle.complete();
    }
  }

  void _announce(GroupJob job) {
    completed = job;
    _toast?.cancel();
    _toast = Timer(const Duration(seconds: 6), dismiss);
  }

  void dismiss() {
    _toast?.cancel();
    completed = null;
    changed();
  }

  void _replace(GroupJob job) {
    final known = [
      ...jobs,
      ...activeJobs,
      ...observedJobs,
      ?updatedJob,
    ].where((j) => j.id == job.id);
    if (known.any((j) => j.revision > job.revision)) return;
    jobs = [job, ...jobs.where((j) => j.id != job.id)]
      ..sort((a, b) => b.sequence.compareTo(a.sequence));
    jobs = jobs.take(20).toList();
    activeJobs = [
      if (job.active) job,
      ...activeJobs.where((j) => j.id != job.id),
    ];
    updatedJob = job;
    removedJob = null;
    updateRevision++;
  }

  Future<void> _command(Map<String, Object?> command) async {
    try {
      final data = await repository.groups(command);
      if (_disposed) return;
      if (data is Map<String, dynamic> && data['id'] is String) {
        _replace(GroupJob(data));
        if (command['kind'] == 'accept' || command['kind'] == 'retry') {
          unawaited(refreshHistory());
        }
      }
      error = null;
    } catch (e) {
      if (_disposed) return;
      error = '$e';
    }
    if (!_disposed) changed();
  }

  Future<void> undo(GroupJob job) async {
    if (_disposed || (!job.canUndo && !_undos.containsKey(job.id))) return;
    if (!_undos.containsKey(job.id) && _undos.length >= 32) {
      _blockedUndo = job;
      changed();
      return;
    }
    final request = _undos.putIfAbsent(job.id, () => _Undo(job));
    bool owns() => !_disposed && identical(_undos[job.id], request);
    if (request.busy) return;
    request.busy = true;
    if (completed?.id == job.id) dismiss();
    changed();
    try {
      GroupJob saved;
      final inspected = request.unknown ? await _inspect(request.job.id) : null;
      if (!owns()) return;
      if (inspected?.undo == true) {
        saved = inspected!;
      } else {
        request.unknown = true;
        try {
          saved = GroupJob(
            await repository.groups({'kind': 'undo', 'id': request.job.id})
                as Map<String, dynamic>,
          );
        } catch (_) {
          if (!owns()) return;
          saved = await _inspect(request.job.id);
          if (!owns()) return;
          if (!saved.undo) {
            request.unknown = false;
            rethrow;
          }
        }
      }
      if (saved.id != request.job.id || !saved.undo) {
        throw StateError('The saved group has not confirmed this Undo.');
      }
      if (!owns()) return;
      _replace(saved);
      _undos.remove(request.job.id);
      if (_blockedUndo?.id == request.job.id) _blockedUndo = null;
      unawaited(refreshMail());
      unawaited(refreshHistory());
      unawaited(pump());
    } catch (e) {
      if (owns()) {
        request.error =
            'Could not confirm Undo for ${request.job.title}. Retry checks this saved group. $e';
      }
    } finally {
      request.busy = false;
      if (!_disposed) changed();
    }
  }

  Future<void> pause(GroupJob job) => _command({'kind': 'pause', 'id': job.id});
  Future<void> resume(GroupJob job) async {
    await _command({'kind': 'resume', 'id': job.id});
    unawaited(pump());
  }

  Future<void> retry(GroupJob job, GroupItem item) async {
    await _command({'kind': 'retry', 'id': job.id, 'position': item.position});
    unawaited(pump());
  }

  Future<void> accept(GroupJob job, GroupItem item) =>
      _command({'kind': 'accept', 'id': job.id, 'position': item.position});

  Future<bool> remove(GroupJob job) async {
    try {
      await repository.groups({'kind': 'remove', 'id': job.id});
      if (_disposed) return false;
      jobs = jobs.where((j) => j.id != job.id).toList();
      activeJobs = activeJobs.where((j) => j.id != job.id).toList();
      _undos.remove(job.id);
      if (_blockedUndo?.id == job.id) _blockedUndo = null;
      removedJob = job.id;
      updatedJob = null;
      updateRevision++;
      error = null;
      changed();
      unawaited(refreshHistory());
      return true;
    } catch (e) {
      if (_disposed) return false;
      error = '$e';
    }
    if (!_disposed) changed();
    return false;
  }

  Future<
    ({
      List<GroupItem> rows,
      int? nextAfter,
      bool hasPrevious,
      int? previousAfter,
    })
  >
  items(GroupJob job, {int? after}) async {
    final data = await repository.groups({
      'kind': 'items',
      'id': job.id,
      'after': after,
    });
    return (
      rows: (data['rows'] as List)
          .map((r) => GroupItem(r as Map<String, dynamic>))
          .toList(),
      nextAfter: data['next_after'] as int?,
      hasPrevious: data['has_previous'] == true,
      previousAfter: data['previous_after'] as int?,
    );
  }

  void dispose() {
    _disposed = true;
    _toast?.cancel();
    _repaint?.cancel();
    _waitingRetry?.cancel();
    final id = !deciding && !_approvalUnknown ? review?.id ?? _cleanup : null;
    if (id != null) unawaited(_retire(id));
  }
}
