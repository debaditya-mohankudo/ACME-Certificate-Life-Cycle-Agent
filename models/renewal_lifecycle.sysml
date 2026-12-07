package RenewalLifecycle {
    doc /* The ACME renewal workflow as a state machine.
         *
         * Ground truth, not inferred: every transition below is transcribed
         * from an add_edge or add_conditional_edges call in
         * agent/graph.py:build_graph. Where the code routes conditionally, the
         * branch names here are the code's own route keys — renewalsNeeded,
         * noRenewals, challengeOk, challengeFailed, nextDomain, allDone, retry,
         * abort — so a reader can match the model to the routing functions
         * without guessing. errorHandler reuses nextDomain/allDone for a skip,
         * modelled as skipToNextDomain and skipAllDone.
         *
         * renewalInfoFetcher (task:27343d3c) is the RFC 9773 ARI step: an
         * advisory, advance-only input that never raises and has no failure
         * edge. Any ARI failure leaves the scanner's records untouched, so
         * the planner sees exactly what the threshold rule sees.
         *
         * Read the shape rather than the node list: this is a LOOP over
         * domains with a single funnel out. pickNextDomain is re-entered from
         * two places — a successful store and a skipped domain with more
         * pending — and every terminal path, success or failure,
         * converges on summaryReporter before END. Nothing exits the machine
         * early, which is what makes a run always produce a report.
         *
         * THE RETRY EDGE IS THE SUBTLE ONE. A retry routes errorHandler ->
         * retryScheduler -> orderInitializer: backoff is applied by a node in
         * the graph rather than by a sleep buried in business logic, and the
         * SAME domain is re-ordered. It must never go through pickNextDomain,
         * which pops the next domain and resets retry_count — that once made a
         * failing domain vanish unrecorded (task:0b35f55f). A skip, by
         * contrast, makes the same nextDomain/allDone decision a successful
         * store makes, with no wait. It must not go to pickNextDomain
         * unconditionally either: on an empty queue pickNextDomain is a no-op
         * and the same domain would be re-ordered forever.
         *
         * EVERY PER-DOMAIN STEP HAS A FAILURE EDGE (task:2f27cd6c). Before,
         * only challengeVerifier could reach errorHandler; an exception in
         * any other step escaped the graph and the remaining domains were
         * never attempted. Now orderInitializer, challengeSetup, csrGenerator,
         * orderFinalizer and certDownloader each route stepFailed ->
         * errorHandler (the *Failed transitions below), driven by the
         * failure_kind field the failure boundary sets. Steps from the
         * finalize POST onwards are post-issuance: errorHandler skips rather
         * than retries them, because a retry re-orders and would issue a
         * duplicate certificate. storageManager records its own failures and
         * has no failure edge. challengeOk is gated positively: only an order
         * marked ready proceeds to csrGenerator. A failed acmeAccountSetup
         * records every pending domain failed and goes straight to
         * summaryReporter (accountFailed): there is no domain to retry. */

    state def RenewalLifecycle {
        doc /* One run of the renewal agent, from scan to report. A loop over
             * domains with a single funnel out: pickNextDomain is re-entered
             * from a successful store or a skipped domain with more pending;
             * a scheduled retry re-enters orderInitializer for the same
             * domain; and every path — success, skip, abort — converges on
             * summaryReporter before END. */

        entry;

        state certificateScanner;
        state renewalInfoFetcher;
        state renewalPlanner;
        state acmeAccountSetup;
        state pickNextDomain;
        state orderInitializer;
        state challengeSetup;
        state challengeVerifier;
        state csrGenerator;
        state orderFinalizer;
        state certDownloader;
        state storageManager;
        state errorHandler;
        state retryScheduler;
        state summaryReporter;

        transition scannerToRenewalInfo
            first certificateScanner
            then renewalInfoFetcher;

        transition renewalInfoToPlanner
            first renewalInfoFetcher
            then renewalPlanner;

        transition renewalsNeeded
            first renewalPlanner
            then acmeAccountSetup;

        transition noRenewals
            first renewalPlanner
            then summaryReporter;

        transition accountToPickDomain
            first acmeAccountSetup
            then pickNextDomain;

        transition accountFailed
            first acmeAccountSetup
            then summaryReporter;

        transition pickDomainToOrder
            first pickNextDomain
            then orderInitializer;

        transition orderToChallengeSetup
            first orderInitializer
            then challengeSetup;

        transition orderFailed
            first orderInitializer
            then errorHandler;

        transition challengeSetupToVerifier
            first challengeSetup
            then challengeVerifier;

        transition challengeSetupFailed
            first challengeSetup
            then errorHandler;

        transition challengeOk
            first challengeVerifier
            then csrGenerator;

        transition challengeFailed
            first challengeVerifier
            then errorHandler;

        transition csrToFinalizer
            first csrGenerator
            then orderFinalizer;

        transition csrFailed
            first csrGenerator
            then errorHandler;

        transition finalizerToDownloader
            first orderFinalizer
            then certDownloader;

        transition finalizeFailed
            first orderFinalizer
            then errorHandler;

        transition downloaderToStorage
            first certDownloader
            then storageManager;

        transition downloadFailed
            first certDownloader
            then errorHandler;

        transition nextDomain
            first storageManager
            then pickNextDomain;

        transition allDone
            first storageManager
            then summaryReporter;

        transition retry
            first errorHandler
            then retryScheduler;

        transition skipToNextDomain
            first errorHandler
            then pickNextDomain;

        transition skipAllDone
            first errorHandler
            then summaryReporter;

        transition abort
            first errorHandler
            then summaryReporter;

        transition retrySchedulerToOrder
            first retryScheduler
            then orderInitializer;
    }
}
