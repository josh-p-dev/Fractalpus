use std::sync::mpsc::{self, Sender};
use std::thread::{self, JoinHandle};

use super::arbiter::SeatArbiter;
use super::types::*;

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SeatStatus {
    pub seat_id: usize,
    pub state: RuntimeState,
    pub generation: u64,
    pub skipped_ticks: u64,
    pub queued_count: usize,
    pub seat_held: bool,
    pub active_drag_owner: Option<String>,
}

enum SeatCommand {
    OptIn {
        scope: FixtureScope,
        now_us: u64,
        reply: Sender<Result<(), RejectReason>>,
    },
    RecordObservation {
        obs: Observation,
        reply: Sender<()>,
    },
    TryAcquire {
        proposal: Proposal,
        now_us: u64,
        tick_id: u64,
        reply: Sender<Result<(), RejectReason>>,
    },
    TryAcquireInRegion {
        proposal: Proposal,
        target_point: (i32, i32),
        now_us: u64,
        tick_id: u64,
        reply: Sender<Result<(), RejectReason>>,
    },
    TryAcquireWithEpoch {
        proposal: Proposal,
        now_us: u64,
        tick_id: u64,
        reply: Sender<Result<u64, RejectReason>>,
    },
    TryAcquireInRegionWithEpoch {
        proposal: Proposal,
        target_point: (i32, i32),
        now_us: u64,
        tick_id: u64,
        reply: Sender<Result<u64, RejectReason>>,
    },
    ReleaseSeatForWait {
        agent_id: String,
        keep_object: ObjectKey,
        reply: Sender<bool>,
    },
    ReleaseSeatForWaitForEpoch {
        agent_id: String,
        keep_object: ObjectKey,
        acquisition_epoch: u64,
        reply: Sender<bool>,
    },
    ReleaseAll {
        agent_id: String,
        key: ObjectKey,
        reply: Sender<()>,
    },
    ReleaseAllForEpoch {
        agent_id: String,
        key: ObjectKey,
        acquisition_epoch: u64,
        reply: Sender<()>,
    },
    Interrupt {
        event: InterruptEvent,
        reply: Sender<InterruptReceipt>,
    },
    Resume {
        now_us: u64,
        reply: Sender<Result<(), RejectReason>>,
    },
    NoteQueued {
        reply: Sender<usize>,
    },
    NoteDequeued {
        reply: Sender<usize>,
    },
    Status {
        reply: Sender<SeatStatus>,
    },
    Shutdown,
}

#[derive(Clone)]
pub struct SeatHandle {
    tx: Sender<SeatCommand>,
}

impl SeatHandle {
    pub fn opt_in(&self, scope: FixtureScope, now_us: u64) -> Result<(), RejectReason> {
        let (reply, rx) = mpsc::channel();
        self.tx
            .send(SeatCommand::OptIn {
                scope,
                now_us,
                reply,
            })
            .map_err(|_| RejectReason::Stopped)?;
        rx.recv().map_err(|_| RejectReason::Stopped)?
    }

    pub fn record_observation(&self, obs: Observation) -> Result<(), RejectReason> {
        let (reply, rx) = mpsc::channel();
        self.tx
            .send(SeatCommand::RecordObservation { obs, reply })
            .map_err(|_| RejectReason::Stopped)?;
        rx.recv().map_err(|_| RejectReason::Stopped)
    }

    pub fn try_acquire(
        &self,
        proposal: Proposal,
        now_us: u64,
        tick_id: u64,
    ) -> Result<(), RejectReason> {
        let (reply, rx) = mpsc::channel();
        self.tx
            .send(SeatCommand::TryAcquire {
                proposal,
                now_us,
                tick_id,
                reply,
            })
            .map_err(|_| RejectReason::Stopped)?;
        rx.recv().map_err(|_| RejectReason::Stopped)?
    }

    pub fn try_acquire_in_region(
        &self,
        proposal: Proposal,
        target_point: (i32, i32),
        now_us: u64,
        tick_id: u64,
    ) -> Result<(), RejectReason> {
        let (reply, rx) = mpsc::channel();
        self.tx
            .send(SeatCommand::TryAcquireInRegion {
                proposal,
                target_point,
                now_us,
                tick_id,
                reply,
            })
            .map_err(|_| RejectReason::Stopped)?;
        rx.recv().map_err(|_| RejectReason::Stopped)?
    }

    pub fn try_acquire_with_epoch(
        &self,
        proposal: Proposal,
        now_us: u64,
        tick_id: u64,
    ) -> Result<u64, RejectReason> {
        let (reply, rx) = mpsc::channel();
        self.tx
            .send(SeatCommand::TryAcquireWithEpoch {
                proposal,
                now_us,
                tick_id,
                reply,
            })
            .map_err(|_| RejectReason::Stopped)?;
        rx.recv().map_err(|_| RejectReason::Stopped)?
    }

    pub fn try_acquire_in_region_with_epoch(
        &self,
        proposal: Proposal,
        target_point: (i32, i32),
        now_us: u64,
        tick_id: u64,
    ) -> Result<u64, RejectReason> {
        let (reply, rx) = mpsc::channel();
        self.tx
            .send(SeatCommand::TryAcquireInRegionWithEpoch {
                proposal,
                target_point,
                now_us,
                tick_id,
                reply,
            })
            .map_err(|_| RejectReason::Stopped)?;
        rx.recv().map_err(|_| RejectReason::Stopped)?
    }

    pub fn release_seat_for_wait(&self, agent_id: &str, keep_object: &ObjectKey) -> bool {
        let (reply, rx) = mpsc::channel();
        if self
            .tx
            .send(SeatCommand::ReleaseSeatForWait {
                agent_id: agent_id.to_string(),
                keep_object: keep_object.clone(),
                reply,
            })
            .is_err()
        {
            return false;
        }
        rx.recv().unwrap_or(false)
    }

    pub fn release_seat_for_wait_for_epoch(
        &self,
        agent_id: &str,
        keep_object: &ObjectKey,
        acquisition_epoch: u64,
    ) -> bool {
        let (reply, rx) = mpsc::channel();
        if self
            .tx
            .send(SeatCommand::ReleaseSeatForWaitForEpoch {
                agent_id: agent_id.to_string(),
                keep_object: keep_object.clone(),
                acquisition_epoch,
                reply,
            })
            .is_err()
        {
            return false;
        }
        rx.recv().unwrap_or(false)
    }

    pub fn release_all(&self, agent_id: &str, key: &ObjectKey) {
        let (reply, rx) = mpsc::channel();
        if self
            .tx
            .send(SeatCommand::ReleaseAll {
                agent_id: agent_id.to_string(),
                key: key.clone(),
                reply,
            })
            .is_ok()
        {
            let _ = rx.recv();
        }
    }

    pub fn release_all_for_epoch(
        &self,
        agent_id: &str,
        key: &ObjectKey,
        acquisition_epoch: u64,
    ) {
        let (reply, rx) = mpsc::channel();
        if self
            .tx
            .send(SeatCommand::ReleaseAllForEpoch {
                agent_id: agent_id.to_string(),
                key: key.clone(),
                acquisition_epoch,
                reply,
            })
            .is_ok()
        {
            let _ = rx.recv();
        }
    }

    pub fn interrupt(&self, event: InterruptEvent) -> Result<InterruptReceipt, RejectReason> {
        let (reply, rx) = mpsc::channel();
        self.tx
            .send(SeatCommand::Interrupt { event, reply })
            .map_err(|_| RejectReason::Stopped)?;
        rx.recv().map_err(|_| RejectReason::Stopped)
    }

    pub fn resume(&self, now_us: u64) -> Result<(), RejectReason> {
        let (reply, rx) = mpsc::channel();
        self.tx
            .send(SeatCommand::Resume { now_us, reply })
            .map_err(|_| RejectReason::Stopped)?;
        rx.recv().map_err(|_| RejectReason::Stopped)?
    }

    pub fn note_queued(&self) -> Result<usize, RejectReason> {
        let (reply, rx) = mpsc::channel();
        self.tx
            .send(SeatCommand::NoteQueued { reply })
            .map_err(|_| RejectReason::Stopped)?;
        rx.recv().map_err(|_| RejectReason::Stopped)
    }

    pub fn note_dequeued(&self) -> Result<usize, RejectReason> {
        let (reply, rx) = mpsc::channel();
        self.tx
            .send(SeatCommand::NoteDequeued { reply })
            .map_err(|_| RejectReason::Stopped)?;
        rx.recv().map_err(|_| RejectReason::Stopped)
    }

    pub fn status(&self) -> Result<SeatStatus, RejectReason> {
        let (reply, rx) = mpsc::channel();
        self.tx
            .send(SeatCommand::Status { reply })
            .map_err(|_| RejectReason::Stopped)?;
        rx.recv().map_err(|_| RejectReason::Stopped)
    }
}

pub struct SeatActor {
    tx: Option<Sender<SeatCommand>>,
    worker: Option<JoinHandle<()>>,
}

impl SeatActor {
    pub fn new(seat_id: usize) -> Self {
        Self::from_arbiter(SeatArbiter::new(seat_id))
    }

    pub fn from_arbiter(mut arbiter: SeatArbiter) -> Self {
        let (tx, rx) = mpsc::channel::<SeatCommand>();
        let worker = thread::spawn(move || {
            while let Ok(cmd) = rx.recv() {
                match cmd {
                    SeatCommand::OptIn {
                        scope,
                        now_us,
                        reply,
                    } => {
                        let _ = reply.send(arbiter.opt_in(scope, now_us));
                    }
                    SeatCommand::RecordObservation { obs, reply } => {
                        arbiter.record_observation(&obs);
                        let _ = reply.send(());
                    }
                    SeatCommand::TryAcquire {
                        proposal,
                        now_us,
                        tick_id,
                        reply,
                    } => {
                        let _ = reply.send(arbiter.try_acquire(&proposal, now_us, tick_id));
                    }
                    SeatCommand::TryAcquireInRegion {
                        proposal,
                        target_point,
                        now_us,
                        tick_id,
                        reply,
                    } => {
                        let _ = reply.send(arbiter.try_acquire_in_region(
                            &proposal,
                            target_point,
                            now_us,
                            tick_id,
                        ));
                    }
                    SeatCommand::TryAcquireWithEpoch {
                        proposal,
                        now_us,
                        tick_id,
                        reply,
                    } => {
                        let res = arbiter.try_acquire(&proposal, now_us, tick_id).map(|()| {
                            arbiter
                                .seat_acquisition_epoch()
                                .expect("seat held after try_acquire")
                        });
                        let _ = reply.send(res);
                    }
                    SeatCommand::TryAcquireInRegionWithEpoch {
                        proposal,
                        target_point,
                        now_us,
                        tick_id,
                        reply,
                    } => {
                        let res = arbiter
                            .try_acquire_in_region(&proposal, target_point, now_us, tick_id)
                            .map(|()| {
                                arbiter
                                    .seat_acquisition_epoch()
                                    .expect("seat held after try_acquire_in_region")
                            });
                        let _ = reply.send(res);
                    }
                    SeatCommand::ReleaseSeatForWait {
                        agent_id,
                        keep_object,
                        reply,
                    } => {
                        let _ = reply.send(arbiter.release_seat_for_wait(&agent_id, &keep_object));
                    }
                    SeatCommand::ReleaseSeatForWaitForEpoch {
                        agent_id,
                        keep_object,
                        acquisition_epoch,
                        reply,
                    } => {
                        let _ = reply.send(arbiter.release_seat_for_wait_for_epoch(
                            &agent_id,
                            &keep_object,
                            acquisition_epoch,
                        ));
                    }
                    SeatCommand::ReleaseAll {
                        agent_id,
                        key,
                        reply,
                    } => {
                        arbiter.release_all(&agent_id, &key);
                        let _ = reply.send(());
                    }
                    SeatCommand::ReleaseAllForEpoch {
                        agent_id,
                        key,
                        acquisition_epoch,
                        reply,
                    } => {
                        arbiter.release_all_for_epoch(&agent_id, &key, acquisition_epoch);
                        let _ = reply.send(());
                    }
                    SeatCommand::Interrupt { event, reply } => {
                        let _ = reply.send(arbiter.interrupt(event));
                    }
                    SeatCommand::Resume { now_us, reply } => {
                        let _ = reply.send(arbiter.resume(now_us));
                    }
                    SeatCommand::NoteQueued { reply } => {
                        arbiter.note_queued();
                        let _ = reply.send(arbiter.queued_count());
                    }
                    SeatCommand::NoteDequeued { reply } => {
                        arbiter.note_dequeued();
                        let _ = reply.send(arbiter.queued_count());
                    }
                    SeatCommand::Status { reply } => {
                        let status = SeatStatus {
                            seat_id: arbiter.seat_id(),
                            state: arbiter.state(),
                            generation: arbiter.generation(),
                            skipped_ticks: arbiter.skipped_ticks(),
                            queued_count: arbiter.queued_count(),
                            seat_held: arbiter.is_seat_held(),
                            active_drag_owner: arbiter
                                .active_drag_owner()
                                .map(|s| s.to_string()),
                        };
                        let _ = reply.send(status);
                    }
                    SeatCommand::Shutdown => break,
                }
            }
        });

        Self {
            tx: Some(tx),
            worker: Some(worker),
        }
    }

    pub fn handle(&self) -> SeatHandle {
        SeatHandle {
            tx: self.tx.as_ref().expect("SeatActor already shut down").clone(),
        }
    }

    pub fn shutdown(mut self) {
        self.shutdown_inner();
    }

    fn shutdown_inner(&mut self) {
        if let Some(tx) = self.tx.take() {
            let _ = tx.send(SeatCommand::Shutdown);
        }
        if let Some(worker) = self.worker.take() {
            let _ = worker.join();
        }
    }
}

impl Drop for SeatActor {
    fn drop(&mut self) {
        self.shutdown_inner();
    }
}
