# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock

"""The Duplicate File Manager core module.

Usage::

    from pydfm.core import analyze, report

    analysis = analyze(["/path/to/tree", "/path/to/another/tree"], db_path=None)
    print(report(analysis))

:func:`analyze` runs the whole pipeline: walk the trees and hash every file and directory
(:func:`build_path_dictionary`), group the paths by digest (:func:`reverse_dictionary`,
:func:`remove_unique_items`), drop the groups explained by duplicated parents
(:func:`remove_redundant_entries`) and compute the likeness of the directories holding
duplicated files (:func:`compute_directory_likeness`).

This is the algorithm of pydfm 3.0.dev3, with its known defects (PLAN.md, section 1): its
reports contain verified false positives and must never be taken as a proof that something can
be deleted.
"""

__all__ = [
    "Analysis",
    "analyze",
    "number_of_files",
    "build_path_dictionary",
    "reverse_dictionary",
    "remove_unique_items",
    "remove_redundant_entries",
    "compute_directory_likeness",
    "report",
    "walk",
]

import collections
import dbm.dumb
import hashlib
import itertools
import os
import warnings
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydfm.file_hash import md5sum

if TYPE_CHECKING:
    from dbm.dumb import _Database as HashCache

LIKENESS_THRESHOLD = 0

# {path: hex digest}
PathDigests = dict[str, str]
# {hex digest: [path, ...]}
DigestGroups = dict[str, list[str]]
# {(directory path, directory path): likeness in percent}
DirectoryLikeness = dict[tuple[str, str], float]


@dataclass(frozen=True)
class Analysis:
    """Result of :func:`analyze` (plain data, all paths absolute)."""

    file_digests: PathDigests
    """Digest of every file found (``{path: md5 hex}``)."""
    dir_digests: PathDigests
    """Digest of every directory found (``{path: md5 hex}``)."""
    duplicated_files: DigestGroups
    """Groups of duplicated files, after the redundancy filter (``{md5 hex: [path, ...]}``)."""
    duplicated_dirs: DigestGroups
    """Groups of duplicated directories, after the redundancy filter."""
    directory_likeness: DirectoryLikeness
    """Likeness (percent) of every pair of directories holding a duplicated file."""


def analyze(root_paths: Sequence[str], db_path: str | None = None) -> Analysis:
    """Find the duplicated files and directories of the trees rooted at ``root_paths``.

    ``db_path`` is the path of the digest cache (``dbm.dumb``), or ``None`` for no cache.
    """
    file_dict, dir_dict = build_path_dictionary(root_paths, db_path)

    reversed_file_dict = remove_unique_items(reverse_dictionary(file_dict))
    reversed_dir_dict = remove_unique_items(reverse_dictionary(dir_dict))

    remove_redundant_entries(reversed_file_dict, dir_dict)
    remove_redundant_entries(reversed_dir_dict, dir_dict)

    directory_likeness_dict = compute_directory_likeness(reversed_file_dict, file_dict, dir_dict)

    return Analysis(
        file_digests=file_dict,
        dir_digests=dir_dict,
        duplicated_files=reversed_file_dict,
        duplicated_dirs=reversed_dir_dict,
        directory_likeness=directory_likeness_dict,
    )


# TOOLS #######################################################################


def number_of_files(root_paths: Sequence[str]) -> int:
    """Return the number of files recursively found in root_paths."""
    count = 0

    # For each root path specified in command line arguments
    for path in root_paths:
        for _, _, file_seq in os.walk(path):
            count += len(file_seq)

    return count


def build_path_dictionary(
    root_paths: Sequence[str], db_path: str | None = None
) -> tuple[PathDigests, PathDigests]:
    """Return dictionaries of all files and directories recursively found
    in root_paths, using path of files (or directories) as key and their
    hashs (MD5, SHA, ...) as value.

    Build two dictionaries are returned: one for files and the other for
    directories."""
    file_dict: PathDigests = {}
    dir_dict: PathDigests = {}

    db = None
    if db_path is not None:
        db = dbm.dumb.open(db_path, "c")

    # For each root path specified in command line arguments
    for path in root_paths:
        local_file_dict, local_dir_dict = walk(path, db)
        file_dict.update(local_file_dict)
        dir_dict.update(local_dir_dict)

    if db is not None:
        db.close()

    return file_dict, dir_dict


def reverse_dictionary(dictionary: PathDigests) -> DigestGroups:
    """Build a reversed dictionary of the one given in argument
    (i.e. keys become values and values become keys).

    reverse_dictionary({key1:val1, key2:val1, key3:val2})
    returns {val1:[key1, key2], val2:[key3]}."""
    reversed_dictionary: DigestGroups = {}

    for key, value in list(dictionary.items()):
        if value not in reversed_dictionary:
            reversed_dictionary[value] = []
        reversed_dictionary[value].append(key)

    return reversed_dictionary


def remove_unique_items(reversed_dict: DigestGroups) -> DigestGroups:
    """Remove non-duplicated items in the reversed dictionary given in
    argument."""
    return {md5: paths for md5, paths in list(reversed_dict.items()) if len(paths) > 1}


def remove_redundant_entries(reversed_dict: DigestGroups, dir_dict: PathDigests) -> None:
    r"""Supprime les fichiers redondants avec les répertoires affichés comme
    clonés...

    reverse_dict = {md5: [path1, path2, ...], ...}

    Pour chaque item du dictionnaire, si le répertoire père de tous les paths
    ont tous le même MD5 et au moins un chemin différent, alors le fichier peut
    être supprimé.

    EXEMPLE1:

        A      B      C
        |      |      |
        D      E      E
       / \    /|\    /|\
      1   2  1 2 3  1 2 3
                 X      X

      AVANT:

      {3283298720787ba7:[B/E, C/E],
       769726937697abff:[A/D/1, B/E/1, C/E/1],
       6bffe3890aa890be:[A/D/2, B/E/2, C/E/2],
       9fbba679127aa8cb:[B/E/3, C/E/3]}

      APRÈS:

      {3283298720787ba7:[B/E, C/E],
       769726937697abff:[A/D/1, B/E/1, C/E/1],
       6bffe3890aa890be:[A/D/2, B/E/2, C/E/2]}

      A/3 doit être retiré du dictinnaire mais pas E/1 et E/2 car sinon, D/1 et
      D/2 seront affiché comme clonés mais pourtant seront seul dans la liste
      des chemins...

    EXEMPLE2 (TODO):

        A      B      C      H
        |      |      |      |
        D      E      E      D
       / \    /|\    /|\    / \
      1   2  1 2 3  1 2 3  1   2
      X   X  X X X  X X X  X   X

      AVANT:

      {3283298720787ba7:[B/E, C/E],
       682763179aab2763:[A/D, H/D],
       769726937697abff:[A/D/1, B/E/1, C/E/1, H/D/1],
       6bffe3890aa890be:[A/D/2, B/E/2, C/E/2, H/D/2],
       9fbba679127aa8cb:[B/E/3, C/E/3]}

      APRÈS:

      {3283298720787ba7:[B/E, C/E],
       682763179aab2763:[A/D, H/D]}

    EXEMPLE3:

        A      B¹     B²
       / \    /|\    /|\
      1¹  1² 1¹1²2  1¹1²2
                 X      X

      AVANT:

      {3283298720787ba7:[B¹, B²],
       769726937697abff:[A/1¹, A/1², B¹/1¹, B¹/1², B²/1¹, B²/1²],
       9fbba679127aa8cb:[B¹/2, B²/2]}

      APRÈS:

      {3283298720787ba7:[B¹, B²],
       769726937697abff:[A/1¹, A/1², B¹/1¹, B¹/1², B²/1¹, B²/1²]}
    """
    keys_to_remove = []

    # reverse_dict = {md5: [path1, path2, ...], ...}
    for md5, path_list in list(reversed_dict.items()):
        parent_md5_set = set()
        parent_path_set = set()

        assert len(path_list) > 1, str(path_list)  # C8: vanishes under python -O.

        for path in path_list:
            parent_path = os.path.dirname(path)
            if parent_path in dir_dict:
                parent_md5 = dir_dict[parent_path]
                parent_md5_set.add(parent_md5)
                parent_path_set.add(parent_path)
            else:
                # Root directories don't have parents in parent_path
                warnings.warn("root directory ? " + path)

        # if all parents have the same content and if there are at least
        # 2 parents
        if len(parent_md5_set) == 1 and len(parent_path_set) > 1:
            keys_to_remove.append(md5)

    for key in keys_to_remove:
        del reversed_dict[key]


def compute_directory_likeness(
    reversed_file_dict: DigestGroups, file_dict: PathDigests, dir_dict: PathDigests
) -> DirectoryLikeness:
    """Compute directories similarity

    reverse_file_dict = {md5: [path1, path2, ...], ...}
    file_dict = {path: md5, ...}
    dir_dict = {path: md5, ...}

    1. construit l'ensemble des répertoires contenant des fichiers clonés

    2. construit la liste des combinaisons possibles de ces répertoires avec
       itertools.combinations():

          [DIR1, DIR2, DIR3] -> ((DIR1,DIR2), (DIR1,DIR3), (DIR2,DIR3))

                                      1 2 3
                                    1 . x x
                                    2 . . x
                                    3 . . .

    3. crée un dictionnaire ayant comme clé les couples construits dans 2.
       et comme valeur le pourcentage de fichiers clonnées dans le couple
       (par rapport à l'union de tous les fichiers du couple):

          {(DIR1, DIR2): PERCENT, ...}

       avec PERCENT = #(DIR1 ∩ DIR2) / #(DIR1 ∪ DIR2) * 100.

    4. retourne ce dictionnaire
    """
    # Construit l'ensemble des répertoires contenant des fichiers clonés
    dir_set = set()
    for paths in list(reversed_file_dict.values()):
        for path in paths:
            dir_set.add(os.path.dirname(path))

    # Make file_dir_dict the "union" of file_dict and dir_dict
    file_dir_dict = file_dict.copy()
    file_dir_dict.update(dir_dict)
    assert len(file_dir_dict) == len(file_dict) + len(dir_dict)  # C8

    # Construit la liste des combinaisons possibles de ces répertoires
    # et le dictionnaire {(DIR1, DIR2): PERCENT, ...}
    # E1: quadratic in the number of directories, with two listdir calls per pair.
    directory_likeness_dict: DirectoryLikeness = {}
    for path_pair in itertools.combinations(dir_set, 2):
        file_path_list_1 = [os.path.join(path_pair[0], name) for name in os.listdir(path_pair[0])]
        file_path_list_2 = [os.path.join(path_pair[1], name) for name in os.listdir(path_pair[1])]

        # C3, C4: KeyError on the entries that walk() skipped (symlinks, unreadable dirs).
        file_md5_list_1 = [file_dir_dict[file_path] for file_path in file_path_list_1]
        file_md5_list_2 = [file_dir_dict[file_path] for file_path in file_path_list_2]

        # On utilise des multisets (collections.Counter en Python) plutot que
        # des sets ou des frozensets car il se peut qu'un meme MD5 soit present
        # plusieurs fois dans le meme repertoire.
        file_md5_multiset_1 = collections.Counter(file_md5_list_1)
        file_md5_multiset_2 = collections.Counter(file_md5_list_2)

        inter_file_multiset = file_md5_multiset_1 & file_md5_multiset_2
        union_file_multiset = file_md5_multiset_1 | file_md5_multiset_2

        likeness = 100.0 * sum(inter_file_multiset.values()) / sum(union_file_multiset.values())

        directory_likeness_dict[path_pair] = likeness

    return directory_likeness_dict


def report(analysis: Analysis) -> str:
    """Return a human readable report text of ``analysis``."""
    reversed_file_dict = analysis.duplicated_files
    reversed_dir_dict = analysis.duplicated_dirs
    directory_likeness_dict = analysis.directory_likeness

    report_str = ""

    # DIRECTORIES
    num_duplicated_dirs = len(reversed_dir_dict)
    if num_duplicated_dirs > 0:
        suffix = "Y" if num_duplicated_dirs == 1 else "IES"
        report_str += f"*** {num_duplicated_dirs} DUPLICATED DIRECTOR{suffix} ***\n\n"
        for paths in list(reversed_dir_dict.values()):
            for path in paths:
                report_str += path + "\n"
            report_str += "\n"
    else:
        report_str += "*** NO DUPLICATED DIRECTORY ***\n\n"

    # DIRECTORIES LIKENESS
    directory_likeness_list = [
        item for item in list(directory_likeness_dict.items()) if LIKENESS_THRESHOLD < item[1] < 100
    ]
    directory_likeness_list.sort(key=lambda x: x[1], reverse=True)
    if len(directory_likeness_list) > 0:
        report_str += "*** DIRECTORIES LIKENESS ***\n"
        report_str += "\n"
        for path_pair, likeness in directory_likeness_list:
            assert len(path_pair) == 2  # C8
            report_str += f"{likeness}%\n"
            report_str += path_pair[0] + "\n"
            report_str += path_pair[1] + "\n"
            report_str += "\n"

    # FILES
    num_duplicated_files = len(reversed_file_dict)
    if num_duplicated_files > 0:
        suffix = "" if num_duplicated_files == 1 else "S"
        report_str += f"*** {num_duplicated_files} DUPLICATED FILE{suffix} ***\n\n"
        for paths in list(reversed_file_dict.values()):
            for path in paths:
                report_str += path + "\n"
            report_str += "\n"
    else:
        report_str += "*** NO DUPLICATED FILE ***\n\n"

    return report_str


# BUILD {PATH:MD5,...} DICTIONARY (WALK THE TREE) #############################


def walk(root_path: str, db: "HashCache | None") -> tuple[PathDigests, PathDigests]:
    """Walk the tree starting from "root_path" and build the {path:md5,...}
    dictionary"""
    local_file_dict: PathDigests = {}
    local_dir_dict: PathDigests = {}

    # current_dir_path = a string, the path to the directory.
    # dir_names        = a list of the names (strings) of the subdirectories in
    #                    current_dir_path (excluding '.' and '..').
    # file_names       = a list of the names (strings) of the non-directory files
    #                    in current_dir_path.
    for current_dir_path, dir_names, file_names in os.walk(
        root_path, topdown=False, followlinks=False
    ):
        # ABSOLUTE PATH OF current_dir_path (A1: symlinks are not resolved)
        current_dir_path = os.path.abspath(current_dir_path)

        # MAKE THE MD5 LIST OF CURRENT_DIR'S CONTENT (REQUIRED TO COMPUTE
        # CURRENT_DIR'S MD5)
        current_dir_md5_list = []

        # CHILD FILES (A3: symlinks are skipped)
        for file_name in file_names:
            file_path = os.path.join(current_dir_path, file_name)

            if not os.path.islink(file_path):
                file_mtime = os.path.getmtime(file_path)
                file_size = os.path.getsize(file_path)
                file_md5: str | None = None

                if db is not None and file_path in db:
                    db_file_mtime, db_file_size, db_file_md5 = db[file_path].split()
                    # D1: bytes compared with a float and an int, never equal (the cache
                    # never hits). D2: a naive fix would feed a bytes digest to the
                    # directory hash below.
                    if (
                        file_mtime == db_file_mtime  # type: ignore[comparison-overlap]
                        and file_size == db_file_size  # type: ignore[comparison-overlap]
                    ):
                        # The file is known and hasn't changed since the
                        # last walk => don't compute the MD5, use the one
                        # in db.
                        file_md5 = db_file_md5  # type: ignore[assignment]

                if file_md5 is None:
                    file_md5 = md5sum(file_path)
                    if db is not None:
                        db[file_path] = f"{file_mtime} {file_size} {file_md5}"

                local_file_dict[file_path] = file_md5

                current_dir_md5_list.append(file_md5)

        # CHILD DIRECTORIES
        for dir_name in dir_names:
            dir_path = os.path.join(current_dir_path, dir_name)

            if not os.path.islink(dir_path):
                try:
                    dir_md5 = local_dir_dict[dir_path]
                    current_dir_md5_list.append(dir_md5)
                except KeyError:
                    # A2: "local_dir_dict[dir_path]" should exist as we are doing a
                    # bottom-up tree walk, unless os.walk could not list dir_path.
                    warnings.warn("can't access " + dir_path, UserWarning)

        # CURRENT_DIRECTORY'S MD5
        current_dir_md5_generator = hashlib.md5()

        # current_dir_md5_list have to be sorted because even for an identical
        # set of items, different order implies different MD5
        current_dir_md5_list.sort()

        # A5, A6: no type tag and no framing (an empty directory hashes like an empty file).
        for item in current_dir_md5_list:
            current_dir_md5_generator.update(bytes(item, "utf-8"))
        local_dir_dict[current_dir_path] = current_dir_md5_generator.hexdigest()

    return local_file_dict, local_dir_dict
