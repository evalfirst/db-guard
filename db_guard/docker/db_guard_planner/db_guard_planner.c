/*
 * db_guard_planner
 *
 * Makes the planner size relations from pg_class (relpages, reltuples,
 * relallvisible) instead of from the physical file length.
 *
 * Stock PostgreSQL computes tuples = (reltuples / relpages) * actual_pages,
 * so a table with zero rows on disk always plans as empty, whatever
 * statistics were restored into pg_class.  db-guard evaluates queries against
 * a schema that holds restored statistics and no rows, so it needs the
 * catalog numbers to win.
 */
#include "postgres.h"

#include <math.h>

#include "access/htup_details.h"
#include "access/itup.h"
#include "catalog/pg_am_d.h"
#include "catalog/pg_class.h"
#include "fmgr.h"
#include "nodes/pathnodes.h"
#include "optimizer/plancat.h"
#include "storage/bufpage.h"
#include "storage/itemid.h"
#include "utils/guc.h"
#include "utils/lsyscache.h"
#include "utils/syscache.h"

PG_MODULE_MAGIC;

void		_PG_init(void);

static get_relation_info_hook_type prev_get_relation_info_hook = NULL;

/* Read-only marker so a client can assert the library is loaded. */
static bool db_guard_hook_loaded = true;

typedef struct ClassStats
{
	char		relkind;
	double		pages;
	double		tuples;
	double		allvisible;
} ClassStats;

static bool
fetch_class_stats(Oid relid, ClassStats *out)
{
	HeapTuple	tp;
	Form_pg_class classForm;

	tp = SearchSysCache1(RELOID, ObjectIdGetDatum(relid));
	if (!HeapTupleIsValid(tp))
		return false;

	classForm = (Form_pg_class) GETSTRUCT(tp);
	out->relkind = classForm->relkind;
	out->pages = (double) classForm->relpages;
	out->tuples = (double) classForm->reltuples;
	out->allvisible = (double) classForm->relallvisible;
	ReleaseSysCache(tp);
	return true;
}

/*
 * Page count for an index that has no statistics of its own, i.e. one the
 * proposed migration created inside the evaluation transaction.
 */
static double
synthesize_index_pages(Oid heapoid, IndexOptInfo *index, double tuples)
{
	double		width = 0;
	double		entry;
	double		usable;
	int			i;

	for (i = 0; i < index->ncolumns; i++)
	{
		int32		w = 0;

		if (index->indexkeys[i] != 0)
			w = get_attavgwidth(heapoid, (AttrNumber) index->indexkeys[i]);
		if (w <= 0 && i < index->nkeycolumns)
			w = get_typavgwidth(index->opcintype[i], -1);
		if (w <= 0)
			w = 32;
		width += w;
	}

	entry = (double) MAXALIGN((Size) (sizeof(IndexTupleData) + width)) + sizeof(ItemIdData);
	usable = (BLCKSZ - SizeOfPageHeaderData - 16) * 0.90;	/* default fillfactor */

	/* leaf pages plus the metapage */
	return ceil(tuples * entry / usable) + 1;
}

/*
 * B-tree root level (0 = the root is a leaf), derived from size.  The real
 * metapage of an empty index always reports 0, which underprices descents.
 */
static int
synthesize_btree_height(double pages, double tuples)
{
	double		fanout;
	double		level_pages;
	int			height = 0;

	if (pages <= 2 || tuples <= 0)
		return 0;

	level_pages = pages - 1;	/* exclude the metapage */
	fanout = tuples / level_pages;
	if (fanout < 2)
		fanout = 2;

	while (level_pages > 1)
	{
		level_pages = ceil(level_pages / fanout);
		height++;
	}
	return height;
}

static void
db_guard_get_relation_info(PlannerInfo *root, Oid relationObjectId,
						   bool inhparent, RelOptInfo *rel)
{
	ClassStats	heap;
	ListCell   *lc;

	if (prev_get_relation_info_hook)
		prev_get_relation_info_hook(root, relationObjectId, inhparent, rel);

	if (!fetch_class_stats(relationObjectId, &heap))
		return;

	if (heap.relkind != RELKIND_RELATION &&
		heap.relkind != RELKIND_MATVIEW &&
		heap.relkind != RELKIND_TOASTVALUE)
		return;

	/*
	 * Leave relations without restored statistics to the stock estimator:
	 * partitioned parents, and tables the proposed migration just created.
	 */
	if (!(heap.pages > 0 || heap.tuples > 0))
		return;

	if (heap.tuples < 0)
		heap.tuples = 0;
	/* relpages is a signed int4 in pg_class; never let it wrap the unsigned BlockNumber */
	if (heap.pages < 0)
		heap.pages = 0;

	rel->pages = (BlockNumber) heap.pages;
	rel->tuples = heap.tuples;
	if (heap.pages > 0)
		rel->allvisfrac = Min(1.0, Max(0.0, heap.allvisible / heap.pages));
	else
		rel->allvisfrac = 0;

	foreach(lc, rel->indexlist)
	{
		IndexOptInfo *index = (IndexOptInfo *) lfirst(lc);
		ClassStats	idx;
		double		ipages;
		double		ituples;

		if (!fetch_class_stats(index->indexoid, &idx))
			continue;

		/*
		 * An index built inside the evaluation transaction has relpages = 1
		 * (its metapage) and reltuples = 0, so only reltuples tells restored
		 * statistics apart from a fresh build.
		 */
		if (idx.tuples > 0)
		{
			ipages = Max(idx.pages, 1);
			/* as in get_relation_info: a full index has one entry per heap row */
			ituples = (index->indpred == NIL) ? heap.tuples : Max(idx.tuples, 0);
		}
		else
		{
			ituples = heap.tuples;
			ipages = synthesize_index_pages(relationObjectId, index, ituples);
		}

		if (ituples > heap.tuples)
			ituples = heap.tuples;

		index->pages = (BlockNumber) ipages;
		index->tuples = ituples;

		if (index->relam == BTREE_AM_OID)
			index->tree_height = synthesize_btree_height(ipages, ituples);
	}
}

void
_PG_init(void)
{
	DefineCustomBoolVariable("db_guard.hook",
							 "Shows that the db_guard_planner library is loaded.",
							 NULL,
							 &db_guard_hook_loaded,
							 true,
							 PGC_INTERNAL,
							 0,
							 NULL, NULL, NULL);
	MarkGUCPrefixReserved("db_guard");

	prev_get_relation_info_hook = get_relation_info_hook;
	get_relation_info_hook = db_guard_get_relation_info;
}
