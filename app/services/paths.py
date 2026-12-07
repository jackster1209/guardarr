import hashlib
import json
import os
import re
import stat
from pathlib import Path, PurePosixPath

from app.domain import SourceFile


class PathError(ValueError):
    pass


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def remote_path(value):
    path = PurePosixPath(value)
    if (path.root != "/" or ".." in path.parts or "\\" in value or "\0" in value
            or path.as_posix() != value):
        raise PathError("Expected a canonical absolute service path")
    return path


def map_storage(value, settings):
    path = remote_path(value)
    applicable = [row for row in settings.path_maps if path.is_relative_to(row.infini)]
    if applicable:
        mapping = max(applicable, key=lambda row: len(PurePosixPath(row.infini).parts))
        relative = path.relative_to(mapping.infini)
        return mapping.local.joinpath(*relative.parts), str(PurePosixPath(mapping.sonarr) / relative)
    return Path(str(path)), str(path)


def local_library_path(value, settings):
    path = remote_path(value)
    applicable = [row for row in settings.path_maps if path.is_relative_to(row.sonarr)]
    if applicable:
        mapping = max(applicable, key=lambda row: len(PurePosixPath(row.sonarr).parts))
        return mapping.local.joinpath(*path.relative_to(mapping.sonarr).parts)
    return Path(str(path))


def real_directory(path):
    if not path.is_absolute() or ".." in path.parts:
        raise PathError("Local directories must be absolute and traversal-free")
    for folder in (*reversed(path.parents), path):
        info = folder.lstat()
        reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        if not stat.S_ISDIR(info.st_mode) or reparse:
            raise PathError("Directory path contains a symlink, junction or non-directory")


def pointer(path, target_root):
    before = path.lstat()
    if not stat.S_ISLNK(before.st_mode):
        raise PathError("Video entry is not a symlink")
    link = os.readlink(path)
    if ".." in Path(link).parts:
        raise PathError("Pointer text contains path traversal")
    # Inspect real directories in the stable namespace without opening the media.
    target = Path(os.path.abspath(path.parent / link))
    if not target_root.is_absolute() or target == target_root or not target.is_relative_to(target_root):
        raise PathError("Pointer target is outside the stable namespace")
    real_directory(target.parent)
    final = target.lstat()
    if not stat.S_ISREG(final.st_mode):
        raise PathError("Stable target is not a visible regular file")
    identity = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if identity(before) != identity(path.lstat()) or link != os.readlink(path):
        raise PathError("Source pointer changed during inspection")
    return digest([link, str(target), identity(before), identity(final)])


def inspect_sources(storage, settings):
    try:
        job, sonarr = map_storage(storage, settings)
        root = settings.completed_root
        if not job.is_relative_to(root):
            raise PathError("Completed path is outside the configured root")
        relative = job.relative_to(root)
        if len(relative.parts) < 2 or relative.parts[0] != settings.category:
            raise PathError("Completed path is outside the dedicated category job folders")
        real_directory(job)
        sources = []
        pending = [job]
        while pending:
            directory = pending.pop()
            real_directory(directory)
            for entry in sorted(directory.iterdir()):
                info = entry.lstat()
                rel = entry.relative_to(job).as_posix()
                destination = str(PurePosixPath(sonarr) / rel)
                ignored = any(re.search(r"(?:^|[\W_])(?:samples?|extras?|trailers?)(?:$|[\W_])",
                                        part, re.I) for part in PurePosixPath(rel).parts)
                reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
                if stat.S_ISDIR(info.st_mode) and not reparse and not ignored:
                    pending.append(entry)
                elif entry.suffix.lower() in settings.extensions or ignored or reparse or stat.S_ISLNK(info.st_mode):
                    if ignored:
                        sources.append(SourceFile(rel, destination, ignored=True))
                    elif entry.suffix.lower() not in settings.extensions:
                        sources.append(SourceFile(rel, destination, issue="Unrecognized symlink or junction"))
                    else:
                        try:
                            fingerprint = pointer(entry, settings.target_root)
                            sources.append(SourceFile(rel, destination, fingerprint))
                        except PathError as error:
                            sources.append(SourceFile(rel, destination, issue=str(error)))
                        except OSError:
                            sources.append(SourceFile(rel, destination, issue="Pointer or stable target unavailable"))
        if not any(not file.ignored for file in sources):
            return tuple(sources), "No eligible video pointers found"
        return tuple(sorted(sources, key=lambda row: row.relative)), ""
    except PathError as error:
        return (), str(error)
    except OSError:
        return (), "Completed folder or mount unavailable"
